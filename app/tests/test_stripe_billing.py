from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from running_drafts import clock
from running_drafts.billing import DAY_MS, Billing, provisional_expiry
from running_drafts.migrations import migrate
from running_drafts.settings import Settings
from running_drafts.stripe_reconciliation import StripeReconciliation


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    settings = Settings(
        app_env="test",
        database_path=tmp_path / "billing.sqlite3",
        allowed_origins=["http://editor.test"],
        public_editor_url="http://editor.test",
        stripe_secret_key="sk_test_fixture",
        stripe_webhook_secret="whsec_fixture",
        stripe_pro_price_id="price_pro",
        stripe_portal_configuration_id="bpc_pro",
        paid_terms_version="2026-12-23",
    )
    migrate(settings)
    account = uuid4()
    now = [int(datetime(2026, 12, 23, tzinfo=UTC).timestamp() * 1000)]
    monkeypatch.setattr(clock, "utc_milliseconds", lambda: now[0])
    client = Mock()
    billing = Billing(settings, client)
    with billing.connection(write=True) as connection:
        connection.execute("INSERT INTO users (id, created_at_ms) VALUES (?, 0)", (str(account),))
    client.v1.customers.create.return_value = SimpleNamespace(id="cus_pro")

    def create_session(params, *, options):
        return SimpleNamespace(
            id="cs_pro",
            status="open",
            url="https://checkout.stripe.test/session",
            client_reference_id=params["client_reference_id"],
        )

    client.v1.checkout.sessions.create.side_effect = create_session
    return billing, client.v1, account, now


def result(data):
    return SimpleNamespace(to_dict=lambda: data)


def event(kind, identifier):
    return {"id": f"evt_{kind}", "type": kind, "data": {"object": {"id": identifier}}}


def local_state(billing, account):
    with billing.connection() as connection:
        return connection.execute(
            """
            SELECT u.plan, b.*
            FROM users u JOIN billing_accounts b ON b.account_id = u.id
            WHERE u.id = ?
            """,
            (str(account),),
        ).fetchone()


def test_checkout_retry_keeps_free_pending_verification(scenario):
    billing, stripe, account, _ = scenario
    first = billing.checkout(account)
    stripe.checkout.sessions.retrieve.return_value = stripe.checkout.sessions.create.side_effect(
        *stripe.checkout.sessions.create.call_args.args,
        **stripe.checkout.sessions.create.call_args.kwargs,
    )
    assert billing.checkout(account) == first
    assert stripe.checkout.sessions.create.call_count == 1
    assert stripe.customers.create.call_count == 1
    (params,) = stripe.checkout.sessions.create.call_args.args
    assert params["consent_collection"] == {"terms_of_service": "required"}
    assert params["managed_payments"] == {"enabled": True}
    assert params["success_url"] == "http://editor.test/account"
    assert local_state(billing, account)["plan"] == "free"


def configure_purchase(scenario):
    billing, stripe, account, now = scenario
    billing.checkout(account)
    attempt = local_state(billing, account)["current_attempt_id"]
    session = {
        "id": "cs_pro",
        "status": "complete",
        "subscription": "sub_pro",
        "customer": "cus_pro",
        "client_reference_id": attempt,
        "consent": {"terms_of_service": "accepted"},
    }
    subscription = {
        "id": "sub_pro",
        "customer": "cus_pro",
        "status": "active",
        "metadata": {"billing_attempt_id": attempt},
        "items": {"data": [{"price": {"id": "price_pro"}}]},
        "latest_invoice": "in_pro",
    }
    invoice = {
        "id": "in_pro",
        "status": "open",
        "amount_paid": 0,
        "parent": {"subscription_details": {"subscription": "sub_pro"}},
        "lines": {
            "data": [
                {
                    "pricing": {"price_details": {"price": "price_pro"}},
                    "period": {"end": (now[0] + 365 * DAY_MS) // 1000},
                }
            ]
        },
    }
    stripe.checkout.sessions.retrieve.return_value = result(session)
    stripe.subscriptions.retrieve.return_value = result(subscription)
    stripe.invoices.retrieve.return_value = result(invoice)
    payment = result({"payment": {"payment_intent": {"status": "processing"}}})
    stripe.invoice_payments.list.return_value.auto_paging_iter.return_value = [payment]
    return invoice, subscription


def test_provisional_access_is_tied_to_first_verified_notification(scenario):
    billing, _, account, now = scenario
    configure_purchase(scenario)
    reconcile = StripeReconciliation(billing)
    completed = event("checkout.session.completed", "cs_pro")
    received = now[0]
    reconcile.event(completed, received)
    row = local_state(billing, account)
    assert row["plan"] == "pro"
    assert row["access_state"] == "provisional"
    assert row["access_until_ms"] == provisional_expiry(received)
    assert billing.capability(account)["canManageSubscription"]
    reconcile.event(completed | {"id": "evt_duplicate"}, received + DAY_MS)
    assert local_state(billing, account)["access_until_ms"] == provisional_expiry(received)
    reconcile.event(event("checkout.session.async_payment_failed", "cs_pro"), received + DAY_MS)
    assert local_state(billing, account)["plan"] == "free"
    reconcile.event(completed | {"id": "evt_late"}, received + DAY_MS)
    assert local_state(billing, account)["plan"] == "free"


def test_reconciliation_applies_grace_and_restores_verified_late_payment(scenario):
    billing, _, account, now = scenario
    invoice, subscription = configure_purchase(scenario)
    reconcile = StripeReconciliation(billing)
    invoice.update(status="paid", amount_paid=2900)
    reconcile.event(event("invoice.paid", "in_pro"), now[0])
    boundary = local_state(billing, account)["paid_until_ms"]
    assert boundary
    invoice.update(id="in_renewal", status="open", amount_paid=0)
    invoice["lines"]["data"][0]["period"]["end"] += 365 * DAY_MS // 1000
    subscription.update(latest_invoice="in_renewal", status="past_due")
    now[0] = boundary
    reconcile.reconcile_due()
    assert local_state(billing, account)["access_state"] == "grace"
    now[0] += 7 * DAY_MS
    reconcile.reconcile_due()
    assert local_state(billing, account)["plan"] == "free"
    invoice.update(status="paid", amount_paid=2900)
    subscription.update(status="active")
    reconcile.reconcile_due()
    assert local_state(billing, account)["plan"] == "pro"
    assert local_state(billing, account)["paid_invoice_id"] == "in_renewal"


def test_full_refund_ends_current_access_and_stops_renewal(scenario):
    billing, stripe, account, now = scenario
    invoice, subscription = configure_purchase(scenario)
    invoice.update(status="paid", amount_paid=2900)
    reconcile = StripeReconciliation(billing)
    reconcile.event(event("invoice.paid", "in_pro"), now[0])

    charge = result(
        {
            "id": "ch_pro",
            "amount_captured": 2900,
            "payment_intent": "pi_pro",
        }
    )
    stripe.charges.retrieve.return_value = charge
    stripe.invoice_payments.list.return_value.auto_paging_iter.return_value = [
        result({"invoice": "in_pro"})
    ]
    refund = SimpleNamespace(status="pending", amount=2900)
    stripe.refunds.list.return_value.auto_paging_iter.return_value = [refund]
    reconcile.refund({"id": "re_pro", "object": "refund", "charge": "ch_pro"})
    assert local_state(billing, account)["plan"] == "pro"
    assert billing.capability(account)["refundPending"]
    stripe.subscriptions.cancel.assert_not_called()

    refund.status = "succeeded"
    reconcile.refund({"id": "re_pro", "object": "refund", "charge": "ch_pro"})
    assert local_state(billing, account)["plan"] == "free"
    assert billing.capability(account)["currentPeriodRefunded"]
    stripe.subscriptions.cancel.assert_called_once_with(
        "sub_pro",
        {"invoice_now": False, "prorate": False},
    )
    subscription["status"] = "canceled"
    reconcile.event(event("customer.subscription.deleted", "sub_pro"), now[0])
    assert local_state(billing, account)["plan"] == "free"


def test_webhook_rejects_unsigned_and_accepts_verified_notification(scenario):
    import hashlib
    import hmac
    import json
    import time

    from fastapi.testclient import TestClient

    from running_drafts.api import create_app

    billing, _, _, _ = scenario
    app = create_app(billing.settings)
    body = json.dumps(
        {
            "object": "event",
            "id": "evt_ignored",
            "type": "customer.created",
            "data": {"object": {"id": "cus_pro"}},
        }
    ).encode()
    timestamp = int(time.time())
    signature = hmac.new(
        b"whsec_fixture",
        str(timestamp).encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    with TestClient(app) as client:
        path = "/api/v1/billing/stripe/webhook"
        assert client.post(path, content=body).status_code == 400
        assert (
            client.post(
                path,
                content=body,
                headers={"Stripe-Signature": f"t={timestamp},v1={signature}"},
            ).status_code
            == 204
        )
        assert client.get("/api/v1/me/billing").status_code == 401


def test_missed_checkout_event_recovers_paid_access_without_provisional_grant(scenario):
    billing, _, account, now = scenario
    invoice, _ = configure_purchase(scenario)
    reconcile = StripeReconciliation(billing)
    now[0] += 6 * 60 * 1000
    reconcile.reconcile_due()
    assert local_state(billing, account)["plan"] == "free"
    invoice.update(status="paid", amount_paid=2900)
    reconcile.reconcile_due()
    assert local_state(billing, account)["plan"] == "pro"
    assert local_state(billing, account)["access_state"] == "paid"
