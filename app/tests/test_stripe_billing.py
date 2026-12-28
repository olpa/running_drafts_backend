from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from stripe import APIConnectionError, InvalidRequestError

from running_drafts import clock
from running_drafts.billing import DAY_MS, Billing, provisional_expiry
from running_drafts.database import DatabaseBusy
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


def test_invoice_webhook_retries_after_concurrent_checkout_update(scenario):
    billing, stripe, account, now = scenario
    invoice, _ = configure_purchase(scenario)
    invoice.update(status="paid", amount_paid=2900)
    reconcile = StripeReconciliation(billing)
    checkout = event("checkout.session.completed", "cs_pro")
    paid = event("invoice.paid", "in_pro")

    def retrieve_invoice(_invoice_id):
        # The invoice webhook's second invoice read happens after it reads the
        # local revision. The Checkout webhook commits before that read returns.
        if stripe.invoices.retrieve.call_count == 2:
            reconcile.event(checkout, now[0])
        return result(invoice)

    stripe.invoices.retrieve.side_effect = retrieve_invoice
    reconcile.event(paid, now[0])

    assert local_state(billing, account)["plan"] == "pro"
    with billing.connection() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM billing_events WHERE processed = 1"
            ).fetchone()[0]
            == 2
        )


def test_scheduled_cancellation_from_cancel_at_ends_paid_access_without_grace(scenario):
    billing, _, account, now = scenario
    invoice, subscription = configure_purchase(scenario)
    invoice.update(status="paid", amount_paid=2900)
    reconcile = StripeReconciliation(billing)
    reconcile.event(event("invoice.paid", "in_pro"), now[0])
    paid_until = local_state(billing, account)["paid_until_ms"]

    subscription.update(cancel_at_period_end=False, cancel_at=paid_until // 1000)
    reconcile.event(event("customer.subscription.updated", "sub_pro"), now[0])
    assert billing.capability(account)["cancelAtPeriodEnd"]
    assert local_state(billing, account)["plan"] == "pro"

    now[0] = paid_until
    reconcile.reconcile_due()
    assert local_state(billing, account)["plan"] == "free"


def test_customer_deleted_event_clears_only_the_current_customer_link(scenario):
    billing, stripe, account, now = scenario
    configure_purchase(scenario)
    original_attempt = local_state(billing, account)["current_attempt_id"]
    reconcile = StripeReconciliation(billing)
    deleted = event("customer.deleted", "cus_pro")
    reconcile.event(deleted, now[0])

    assert local_state(billing, account)["stripe_customer_id"] is None
    with billing.connection() as connection:
        attempt = connection.execute(
            "SELECT state, stripe_session_id FROM billing_checkout_attempts WHERE id = ?",
            (original_attempt,),
        ).fetchone()
        assert tuple(attempt) == ("closed", "cs_pro")

    stripe.customers.create.return_value = SimpleNamespace(id="cus_replacement")
    stripe.checkout.sessions.create.side_effect = None
    stripe.checkout.sessions.create.return_value = SimpleNamespace(
        id="cs_replacement", status="open", url="https://checkout.stripe.test/replacement"
    )
    billing.checkout(account)
    reconcile.event(deleted | {"id": "evt_duplicate_customer_deleted"}, now[0])
    assert local_state(billing, account)["stripe_customer_id"] == "cus_replacement"
    assert local_state(billing, account)["plan"] == "free"


def test_checkout_replaces_deleted_customer_and_reuses_the_new_session(scenario):
    billing, stripe, account, _ = scenario
    billing.checkout(account)
    first_attempt = local_state(billing, account)["current_attempt_id"]
    billing.close_open_attempt(first_attempt)

    replacement = SimpleNamespace(
        id="cs_replacement", status="open", url="https://checkout.stripe.test/replacement"
    )
    stripe.checkout.sessions.create.side_effect = [
        InvalidRequestError("No such customer: 'cus_pro'", None, code="resource_missing"),
        replacement,
    ]
    stripe.customers.create.return_value = SimpleNamespace(id="cus_replacement")
    stripe.checkout.sessions.retrieve.return_value = replacement

    assert billing.checkout(account) == replacement.url
    assert billing.checkout(account) == replacement.url
    old_call, new_call = stripe.checkout.sessions.create.call_args_list[-2:]
    assert old_call.args[0]["customer"] == "cus_pro"
    assert new_call.args[0]["customer"] == "cus_replacement"
    assert old_call.kwargs["options"] != new_call.kwargs["options"]
    assert stripe.checkout.sessions.create.call_count == 3
    assert stripe.customers.create.call_count == 2
    assert local_state(billing, account)["plan"] == "free"


def test_checkout_preserves_customer_link_for_an_unrelated_missing_resource(scenario):
    billing, stripe, account, _ = scenario
    stripe.checkout.sessions.create.side_effect = InvalidRequestError(
        "No such price", "line_items[0][price]", code="resource_missing"
    )

    with pytest.raises(InvalidRequestError):
        billing.checkout(account)

    assert local_state(billing, account)["stripe_customer_id"] == "cus_pro"
    assert stripe.customers.create.call_count == 1


def test_stripe_outage_keeps_pro_for_seven_days_after_paid_period(scenario):
    billing, stripe, account, now = scenario
    invoice, _ = configure_purchase(scenario)
    invoice.update(status="paid", amount_paid=2900)
    reconcile = StripeReconciliation(billing)
    reconcile.event(event("invoice.paid", "in_pro"), now[0])
    now[0] = local_state(billing, account)["paid_until_ms"]
    stripe.subscriptions.retrieve.side_effect = APIConnectionError("fixture outage")

    with pytest.raises(DatabaseBusy):
        reconcile.reconcile_due()
    row = local_state(billing, account)
    assert row["plan"] == "pro"
    assert row["access_state"] == "grace"
    assert row["access_until_ms"] == now[0] + 7 * DAY_MS

    now[0] += 7 * DAY_MS
    with pytest.raises(DatabaseBusy):
        reconcile.reconcile_due()
    assert local_state(billing, account)["plan"] == "free"


def test_refunding_an_older_invoice_keeps_current_paid_access(scenario):
    billing, stripe, account, now = scenario
    invoice, subscription = configure_purchase(scenario)
    invoice.update(status="paid", amount_paid=2900)
    reconcile = StripeReconciliation(billing)
    reconcile.event(event("invoice.paid", "in_pro"), now[0])
    old_boundary = local_state(billing, account)["paid_until_ms"]
    now[0] = old_boundary
    renewed = deepcopy(invoice)
    renewed["id"] = "in_renewal"
    renewed["lines"]["data"][0]["period"]["end"] += 365 * DAY_MS // 1000
    subscription["latest_invoice"] = renewed["id"]
    invoices = {invoice["id"]: invoice, renewed["id"]: renewed}
    stripe.invoices.retrieve.side_effect = lambda invoice_id: result(invoices[invoice_id])
    reconcile.event(event("invoice.paid", renewed["id"]) | {"id": "evt_renewal"}, now[0])

    stripe.charges.retrieve.return_value = result(
        {"amount_captured": 2900, "payment_intent": "pi_old"}
    )
    stripe.invoice_payments.list.return_value.auto_paging_iter.return_value = [
        result({"invoice": invoice["id"]})
    ]
    stripe.refunds.list.return_value.auto_paging_iter.return_value = [
        SimpleNamespace(status="succeeded", amount=2900)
    ]
    reconcile.refund({"id": "re_old", "object": "refund", "charge": "ch_old"})

    row = local_state(billing, account)
    assert row["plan"] == "pro"
    assert row["paid_invoice_id"] == renewed["id"]
    assert row["paid_until_ms"] == old_boundary + 365 * DAY_MS
    stripe.subscriptions.cancel.assert_not_called()


def test_operator_recovers_missing_link_and_reuses_it_for_webhooks(scenario, monkeypatch, capsys):
    from running_drafts import cli

    billing, stripe, account, now = scenario
    invoice, subscription = configure_purchase(scenario)
    original_attempt = subscription["metadata"]["billing_attempt_id"]
    with billing.connection(write=True) as connection:
        connection.execute("DELETE FROM billing_accounts WHERE account_id = ?", (str(account),))
    stripe.reset_mock()
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DATABASE_PATH", str(billing.settings.database_path))
    monkeypatch.setenv("STRIPE_PRO_PRICE_ID", "price_pro")
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)

    def run(command, *args):
        return cli.run([command, "--account-id", str(account), *args])

    assert run("billing-reconcile") == 0
    assert "no_stripe_link" in capsys.readouterr().out
    assert (
        run(
            "billing-link",
            "--customer-id",
            "cus_pro",
            "--subscription-id",
            "sub_pro",
            "--reason",
            "verified purchase",
        )
        == 0
    )
    assert '"reason":"verified purchase"' in capsys.readouterr().out
    assert local_state(billing, account)["plan"] == "free"
    assert not stripe.mock_calls

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fixture")
    monkeypatch.setattr(
        cli.stripe, "StripeClient", lambda *args, **kwargs: SimpleNamespace(v1=stripe)
    )
    stripe.subscriptions.retrieve.side_effect = APIConnectionError("offline")
    assert run("billing-reconcile") == 1
    assert "APIConnectionError" in capsys.readouterr().err
    assert local_state(billing, account)["plan"] == "free"
    stripe.subscriptions.retrieve.side_effect = None
    stripe.subscriptions.retrieve.return_value = result(subscription | {"customer": "cus_wrong"})
    assert run("billing-reconcile") == 1
    assert "does not match" in capsys.readouterr().err
    assert local_state(billing, account)["plan"] == "free"

    stripe.subscriptions.retrieve.return_value = result(subscription)
    stripe.invoices.retrieve.return_value = result(
        invoice | {"status": "paid", "amount_paid": 2900}
    )
    assert run("billing-reconcile") == 0
    assert '"plan":"pro"' in capsys.readouterr().out
    assert local_state(billing, account)["plan"] == "pro"
    stripe.checkout.sessions.retrieve.assert_not_called()
    assert run("billing-inspect") == 0
    inspection = capsys.readouterr().out
    assert '"operator_repaired":1' in inspection
    assert '"verified_terms_at_ms":null' in inspection
    assert original_attempt not in inspection

    now[0] += 366 * DAY_MS
    stripe.subscriptions.retrieve.return_value = result(
        subscription | {"status": "canceled", "cancel_at_period_end": True}
    )
    StripeReconciliation(billing).event(event("customer.subscription.deleted", "sub_pro"), now[0])
    assert local_state(billing, account)["plan"] == "free"


def test_operator_link_conflict_and_manual_downgrade_are_local(scenario):
    from running_drafts.allowances import Plan
    from running_drafts.billing_admin import BillingAdministration, BillingAdminSettings

    billing, stripe, account, _ = scenario
    other = uuid4()
    with billing.connection(write=True) as connection:
        connection.execute("INSERT INTO users (id, created_at_ms) VALUES (?, 0)", (str(other),))
        connection.execute(
            "UPDATE users SET stored_audio_bytes = 321 WHERE id = ?", (str(account),)
        )
    admin = BillingAdministration(
        BillingAdminSettings(
            app_env="test",
            database_path=billing.settings.database_path,
            stripe_pro_price_id="price_pro",
        )
    )
    admin.set_plan(account, Plan.PRO)
    admin.attach(account, "cus_pro", "sub_pro")
    with pytest.raises(RuntimeError, match=str(account)):
        admin.attach(other, "cus_other", "sub_pro")
    with pytest.raises(RuntimeError, match="Detach"):
        admin.set_plan(account, Plan.FREE)

    admin.detach(account)
    assert admin.inspect(account)["plan"] == "pro"
    assert admin.reconciliation_target(account) is None
    assert admin.attach(other, "cus_pro", "sub_pro").after["stripe_subscription_id"] == "sub_pro"
    admin.set_plan(account, Plan.FREE)
    assert admin.inspect(account)["plan"] == "free"
    with billing.connection() as connection:
        assert (
            connection.execute(
                "SELECT stored_bytes FROM allowance_grants "
                "WHERE account_id = ? AND kind = 'downgrade'",
                (str(account),),
            ).fetchone()[0]
            == 321
        )
    assert not stripe.mock_calls
