import logging
from uuid import UUID

import stripe

from running_drafts import clock
from running_drafts.account_admin import AccountAdministration
from running_drafts.allowances import Plan
from running_drafts.billing import DAY_MS, StripeBilling, provisional_expiry
from running_drafts.database import DatabaseBusy

logger = logging.getLogger(__name__)

CHECKOUT_EVENTS = frozenset(
    {
        "checkout.session.completed",
        "checkout.session.expired",
        "checkout.session.async_payment_failed",
        "checkout.session.async_payment_succeeded",
    }
)
INVOICE_EVENTS = frozenset({"invoice.paid", "invoice.payment_failed"})
SUBSCRIPTION_EVENTS = frozenset({"customer.subscription.updated", "customer.subscription.deleted"})
REFUND_EVENTS = frozenset({"charge.refunded", "refund.created", "refund.updated"})


class BillingVerificationError(RuntimeError):
    """Stripe returned a record that cannot verify this Account's billing state."""


class BillingRevisionChanged(DatabaseBusy):
    """Another delivery changed billing state while Stripe was being read."""


def stripe_id(value) -> str | None:
    return value.get("id") if isinstance(value, dict) else value


def invoice_subscription(invoice: dict) -> str | None:
    parent = invoice.get("parent") or {}
    return stripe_id((parent.get("subscription_details") or {}).get("subscription"))


class StripeReconciliation:
    def __init__(self, billing: StripeBilling) -> None:
        self.billing = billing
        self.stripe = billing.stripe

    def event(self, event: dict, received_ms: int) -> None:
        kind = event["type"]
        supported = CHECKOUT_EVENTS | INVOICE_EVENTS | SUBSCRIPTION_EVENTS | REFUND_EVENTS
        if kind not in supported and kind != "customer.deleted":
            return

        with self.billing.connection(write=True) as connection:
            connection.execute(
                """
                INSERT INTO billing_events(stripe_event_id, first_received_ms) VALUES (?, ?)
                ON CONFLICT DO NOTHING
                """,
                (event["id"], received_ms),
            )
            record = connection.execute(
                "SELECT * FROM billing_events WHERE stripe_event_id = ?", (event["id"],)
            ).fetchone()
        if record["processed"]:
            return

        obj = event["data"]["object"]
        first_received = record["first_received_ms"]
        if kind in CHECKOUT_EVENTS:
            self.checkout_session(
                obj["id"],
                first_received=first_received,
                checkout_failure=kind == "checkout.session.async_payment_failed",
            )
        elif kind in INVOICE_EVENTS:
            invoice = self.stripe.invoices.retrieve(obj["id"]).to_dict()
            self.subscription(invoice_subscription(invoice), notification_invoice=invoice)
        elif kind in SUBSCRIPTION_EVENTS:
            self.subscription(obj["id"])
        elif kind == "customer.deleted":
            self.billing.detach_customer(obj["id"])
        else:
            self.refund(obj)

        with self.billing.connection(write=True) as connection:
            connection.execute(
                "UPDATE billing_events SET processed = 1 WHERE stripe_event_id = ?", (event["id"],)
            )

    def checkout_session(
        self,
        session_id: str,
        *,
        first_received: int | None = None,
        checkout_failure: bool = False,
    ) -> None:
        session = self.stripe.checkout.sessions.retrieve(session_id).to_dict()
        if session.get("status") == "expired":
            with self.billing.connection() as connection:
                attempt = connection.execute(
                    """
                    SELECT a.id FROM billing_checkout_attempts a
                    JOIN billing_accounts b ON a.id = b.current_attempt_id
                    WHERE a.id = ? AND b.stripe_customer_id = ?
                      AND (a.stripe_session_id IS NULL OR a.stripe_session_id = ?)
                    """,
                    (
                        session.get("client_reference_id"),
                        stripe_id(session.get("customer")),
                        session_id,
                    ),
                ).fetchone()
            if attempt:
                self.billing.close_open_attempt(attempt["id"])
        elif (
            session.get("status") == "complete"
            and (session.get("consent") or {}).get("terms_of_service") == "accepted"
        ):
            self.subscription(
                stripe_id(session.get("subscription")),
                session=session,
                first_received=first_received,
                checkout_failure=checkout_failure,
            )

    def reconcile_account(self, account: UUID, attempt_id: str, subscription_id: str) -> Plan:
        try:
            plan = self.subscription(subscription_id, operator_target=(str(account), attempt_id))
        except DatabaseBusy as error:
            raise RuntimeError("Billing data was busy or changed during reconciliation") from error

        assert plan is not None
        return plan

    @staticmethod
    def _subscription_attempt(connection, subscription: dict):
        return connection.execute(
            """
            SELECT b.*, a.id AS attempt_id, a.price_id, a.state, a.verified_terms_at_ms,
                   a.stripe_session_id, a.stripe_subscription_id, a.operator_repaired
            FROM billing_accounts b
            JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
            WHERE (a.operator_repaired = 1 AND a.stripe_subscription_id = ?)
               OR (a.operator_repaired = 0 AND a.id = ?)
            ORDER BY a.operator_repaired DESC LIMIT 1
            """,
            (subscription["id"], (subscription.get("metadata") or {}).get("billing_attempt_id")),
        ).fetchone()

    @staticmethod
    def _verification_failure(operator_target, outcome: str, explanation: str) -> None:
        if operator_target:
            raise BillingVerificationError(explanation)
        logger.warning("billing outcome=%s", outcome)

    def subscription(
        self,
        subscription_id: str | None,
        *,
        session: dict | None = None,
        first_received: int | None = None,
        checkout_failure: bool = False,
        notification_invoice: dict | None = None,
        operator_target: tuple[str, str] | None = None,
    ) -> Plan | None:
        if not subscription_id:
            return
        for attempt in range(3):
            try:
                return self._reconcile_subscription(
                    subscription_id,
                    session=session,
                    first_received=first_received,
                    checkout_failure=checkout_failure,
                    notification_invoice=notification_invoice,
                    operator_target=operator_target,
                )
            except BillingRevisionChanged:
                if attempt == 2:
                    logger.warning("billing outcome=concurrent_update_retry_exhausted")
                    raise

    def _reconcile_subscription(
        self,
        subscription_id: str,
        *,
        session: dict | None,
        first_received: int | None,
        checkout_failure: bool,
        notification_invoice: dict | None,
        operator_target: tuple[str, str] | None,
    ) -> Plan | None:
        if operator_target:
            with self.billing.connection() as connection:
                row = connection.execute(
                    """
                    SELECT b.*, a.id AS attempt_id, a.price_id, a.state, a.verified_terms_at_ms,
                           a.stripe_session_id, a.stripe_subscription_id, a.operator_repaired
                    FROM billing_accounts b
                    JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
                    WHERE b.account_id = ? AND a.id = ? AND a.stripe_subscription_id = ?
                    """,
                    (*operator_target, subscription_id),
                ).fetchone()
            if row is None:
                raise BillingVerificationError(
                    "The saved Stripe link changed during reconciliation"
                )
        else:
            subscription = self.stripe.subscriptions.retrieve(subscription_id).to_dict()
            with self.billing.connection() as connection:
                row = self._subscription_attempt(connection, subscription)
            if row is None:
                logger.info("billing outcome=inactive_attempt")
                return

        attempt_id = row["attempt_id"]
        # Read Stripe after observing the local revision. The write below
        # retries if another delivery changes billing state in the meantime.
        subscription = self.stripe.subscriptions.retrieve(subscription_id).to_dict()
        if subscription.get("id") != subscription_id:
            self._verification_failure(
                operator_target, "identity_mismatch", "Stripe returned a different Subscription ID"
            )
            return
        if (
            not row["operator_repaired"]
            and (subscription.get("metadata") or {}).get("billing_attempt_id") != attempt_id
        ):
            self._verification_failure(
                operator_target,
                "identity_mismatch",
                "The Stripe Subscription does not identify this Account's current Checkout attempt",
            )
            return
        if (
            row["stripe_customer_id"] != stripe_id(subscription.get("customer"))
            or row["stripe_subscription_id"] not in (None, subscription_id)
            or (
                session
                and (
                    session.get("client_reference_id") != attempt_id
                    or stripe_id(session.get("customer")) != row["stripe_customer_id"]
                    or row["stripe_session_id"] not in (None, session["id"])
                )
            )
        ):
            self._verification_failure(
                operator_target,
                "identity_mismatch",
                "The Stripe Customer or Subscription does not match the saved billing link",
            )
            return
        if not row["operator_repaired"] and not row["verified_terms_at_ms"] and not session:
            if row["stripe_session_id"]:
                candidate = self.stripe.checkout.sessions.retrieve(
                    row["stripe_session_id"]
                ).to_dict()
                if (
                    candidate.get("status") == "complete"
                    and stripe_id(candidate.get("subscription")) == subscription_id
                    and candidate.get("client_reference_id") == attempt_id
                    and stripe_id(candidate.get("customer")) == row["stripe_customer_id"]
                    and (candidate.get("consent") or {}).get("terms_of_service") == "accepted"
                ):
                    session = candidate
            if not session:
                self._verification_failure(
                    operator_target,
                    "unverified_terms",
                    "Paid terms acceptance could not be verified",
                )
                return

        items = (subscription.get("items") or {}).get("data") or []
        if len(items) != 1 or stripe_id(items[0].get("price")) != row["price_id"]:
            self._verification_failure(
                operator_target,
                "unknown_price",
                "The Stripe Subscription does not contain the expected Running Drafts Pro Price",
            )
            return
        latest_id = stripe_id(subscription.get("latest_invoice"))
        latest = self.stripe.invoices.retrieve(latest_id).to_dict() if latest_id else {}
        if operator_target and latest_id and invoice_subscription(latest) != subscription_id:
            raise BillingVerificationError(
                "The Stripe invoice does not belong to the saved subscription"
            )
        invoice = latest
        if notification_invoice and not self.paid_until(latest, row["price_id"]):
            invoice = notification_invoice
        paid_until = self.paid_until(invoice, row["price_id"])
        now = clock.utc_milliseconds()
        paid_invoice_id = row["paid_invoice_id"]
        paid_boundary = row["paid_until_ms"]
        access = row["access_state"]
        expires = row["access_until_ms"]
        state = row["state"]
        status = subscription.get("status")
        if not status:
            self._verification_failure(
                operator_target, "missing_status", "The Stripe Subscription has no status"
            )
            return
        cancellation = subscription.get("cancellation_details") or {}
        ends_at_period = bool(
            subscription.get("cancel_at_period_end")
            or subscription.get("cancel_at")
            or (status == "canceled" and cancellation.get("reason") == "cancellation_requested")
        )
        terminal = status in {"canceled", "incomplete_expired", "unpaid"}
        refunded = row["refunded_invoice_id"]
        if (
            paid_until
            and paid_until > now
            and paid_until >= (paid_boundary or 0)
            and invoice["id"] != refunded
            and status in {"active", "past_due", "canceled"}
        ):
            paid_boundary = paid_until
            paid_invoice_id = invoice["id"]
            access, expires, state = "paid", paid_until, "paid"
        elif not paid_boundary:
            if terminal or checkout_failure:
                access, expires, state = None, None, "closed"
            elif state == "open" and first_received is not None and self.is_processing(latest):
                expires = provisional_expiry(first_received)
                access = "provisional" if expires > now else None
                state = "processing"
        if paid_boundary and access in {"paid", "grace"} and now >= paid_boundary:
            expires = paid_boundary if ends_at_period else paid_boundary + 7 * DAY_MS
            access = "grace" if now < expires else None
        if expires and now >= expires:
            access = None
        if terminal and access is None:
            state = "closed"

        with self.billing.connection(write=True) as connection:
            updated = connection.execute(
                """
                UPDATE billing_accounts SET revision = revision + 1, access_state = ?,
                    access_until_ms = ?, paid_until_ms = ?, paid_invoice_id = ?,
                    cancel_at_period_end = ?,
                    refund_pending = CASE WHEN paid_invoice_id IS ? THEN refund_pending ELSE 0 END
                WHERE account_id = ? AND current_attempt_id = ? AND revision = ?
                """,
                (
                    access,
                    expires,
                    paid_boundary,
                    paid_invoice_id,
                    ends_at_period,
                    paid_invoice_id,
                    row["account_id"],
                    attempt_id,
                    row["revision"],
                ),
            )
            if updated.rowcount != 1:
                raise BillingRevisionChanged
            connection.execute(
                """
                UPDATE billing_checkout_attempts SET state = ?,
                    stripe_session_id = COALESCE(stripe_session_id, ?),
                    stripe_subscription_id = ?,
                    verified_terms_at_ms = COALESCE(verified_terms_at_ms, ?)
                WHERE id = ?
                """,
                (
                    state,
                    session["id"] if session else None,
                    subscription_id,
                    None
                    if row["operator_repaired"]
                    else (first_received if first_received is not None else now),
                    attempt_id,
                ),
            )
            return self.apply_plan(connection, row["account_id"], access)

    def is_processing(self, invoice: dict) -> bool:
        if not invoice or invoice.get("status") != "open":
            return False
        payments = self.stripe.invoice_payments.list(
            {
                "invoice": invoice["id"],
                "expand": ["data.payment.payment_intent"],
            }
        )
        for payment in payments.auto_paging_iter():
            intent = payment.to_dict()["payment"].get("payment_intent")
            if isinstance(intent, dict) and intent.get("status") == "processing":
                return True
        return False

    @staticmethod
    def paid_until(invoice: dict, price_id: str) -> int | None:
        if invoice.get("status") != "paid" or not invoice.get("amount_paid"):
            return None
        matches = [
            line["period"]["end"] * 1000
            for line in (invoice.get("lines") or {}).get("data", [])
            if stripe_id(((line.get("pricing") or {}).get("price_details") or {}).get("price"))
            == price_id
        ]
        return max(matches, default=None)

    def refund(self, obj: dict) -> None:
        charge_id = obj["id"] if obj["object"] == "charge" else stripe_id(obj.get("charge"))
        if not charge_id:
            return
        charge = self.stripe.charges.retrieve(charge_id).to_dict()
        if not charge.get("payment_intent") or not charge["amount_captured"]:
            return
        refunds = list(self.stripe.refunds.list({"charge": charge_id}).auto_paging_iter())
        succeeded = sum(refund.amount for refund in refunds if refund.status == "succeeded")
        pending = any(refund.status in {"pending", "requires_action"} for refund in refunds)
        payments = self.stripe.invoice_payments.list(
            {
                "payment": {"type": "payment_intent", "payment_intent": charge["payment_intent"]},
                "status": "paid",
            }
        )
        for payment in payments.auto_paging_iter():
            invoice_id = stripe_id(payment.to_dict()["invoice"])
            invoice = self.stripe.invoices.retrieve(invoice_id).to_dict()
            subscription_id = invoice_subscription(invoice)
            if not subscription_id:
                continue
            subscription = self.stripe.subscriptions.retrieve(subscription_id).to_dict()
            latest = stripe_id(subscription.get("latest_invoice"))
            newest = (
                self.stripe.invoices.retrieve(latest).to_dict()
                if latest and latest != invoice_id
                else {}
            )
            fully_refunded = succeeded >= max(charge["amount_captured"], invoice["amount_paid"])
            with self.billing.connection(write=True) as connection:
                row = self._subscription_attempt(connection, subscription)
                if (
                    not row
                    or row["stripe_customer_id"] != stripe_id(subscription.get("customer"))
                    or row["stripe_subscription_id"] not in (None, subscription_id)
                ):
                    continue
                attempt_id = row["attempt_id"]
                paid_until = self.paid_until(invoice, row["price_id"])
                is_current = row["paid_invoice_id"] == invoice_id or (
                    stripe_id(subscription.get("latest_invoice")) == invoice_id
                    and paid_until
                    and paid_until >= (row["paid_until_ms"] or 0)
                )
                newer_paid_until = self.paid_until(newest, row["price_id"])
                if newer_paid_until and newer_paid_until > (paid_until or 0):
                    is_current = False
                if not is_current:
                    continue
                if fully_refunded:
                    connection.execute(
                        """
                        UPDATE billing_accounts SET access_state = NULL, access_until_ms = NULL,
                            paid_until_ms = ?, paid_invoice_id = ?, refunded_invoice_id = ?,
                            refund_pending = 0, revision = revision + 1
                        WHERE account_id = ?
                        """,
                        (paid_until, invoice_id, invoice_id, row["account_id"]),
                    )
                    self.apply_plan(connection, row["account_id"], None)
                else:
                    connection.execute(
                        """
                        UPDATE billing_accounts SET refund_pending = ?, revision = revision + 1
                        WHERE account_id = ?
                        """,
                        (pending, row["account_id"]),
                    )
            if fully_refunded:
                subscription = self.stripe.subscriptions.retrieve(subscription_id).to_dict()
                latest = stripe_id(subscription.get("latest_invoice"))
                if latest and latest != invoice_id:
                    newest = self.stripe.invoices.retrieve(latest).to_dict()
                    newer_paid_until = self.paid_until(newest, row["price_id"])
                    if newer_paid_until and newer_paid_until > (paid_until or 0):
                        self.subscription(subscription_id, notification_invoice=newest)
                        continue
                if subscription["status"] != "canceled" and not (
                    subscription.get("cancel_at_period_end") or subscription.get("cancel_at")
                ):
                    self.stripe.subscriptions.cancel(
                        subscription_id,
                        {
                            "invoice_now": False,
                            "prorate": False,
                        },
                    )
                with self.billing.connection(write=True) as connection:
                    connection.execute(
                        """
                        UPDATE billing_checkout_attempts SET state = 'closed',
                            stripe_subscription_id = COALESCE(stripe_subscription_id, ?)
                        WHERE id = ?
                        """,
                        (subscription_id, attempt_id),
                    )

    @staticmethod
    def apply_plan(connection, account_id: str, access: str | None) -> Plan:
        desired = Plan.PRO if access else Plan.FREE
        current = connection.execute(
            "SELECT plan FROM users WHERE id = ?", (account_id,)
        ).fetchone()
        if current[0] != desired.value:
            outcome = AccountAdministration.apply_plan(connection, UUID(account_id), desired)
            logger.info("billing transition from=%s to=%s", outcome.before, outcome.after)
        return desired

    def reconcile_due(self, *, lead_ms: int = DAY_MS) -> None:
        now = clock.utc_milliseconds()
        with self.billing.connection() as connection:
            subscriptions = connection.execute(
                """
                SELECT a.stripe_subscription_id
                FROM billing_accounts b
                JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
                WHERE a.stripe_subscription_id IS NOT NULL AND a.state != 'closed'
                  AND (b.access_until_ms <= ? OR b.access_state = 'grace')
                """,
                (now + lead_ms,),
            ).fetchall()
            attempts = connection.execute(
                """
                SELECT a.stripe_session_id
                FROM billing_accounts b
                JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
                WHERE a.state = 'open' AND a.stripe_session_id IS NOT NULL
                  AND a.created_at_ms <= ?
                """,
                (now - 5 * 60 * 1000,),
            ).fetchall()
        incomplete = False
        for row in attempts:
            try:
                self.checkout_session(row["stripe_session_id"])
            except stripe.StripeError, DatabaseBusy:
                incomplete = True
                logger.warning("billing outcome=checkout_reconciliation_retry")
        for row in subscriptions:
            try:
                self.subscription(row["stripe_subscription_id"])
            except stripe.StripeError, DatabaseBusy:
                incomplete = True
                logger.warning("billing outcome=reconciliation_retry")
        with self.billing.connection(write=True) as connection:
            rows = connection.execute(
                """
                SELECT * FROM billing_accounts
                WHERE access_state IS NOT NULL AND access_until_ms <= ?
                """,
                (now,),
            ).fetchall()
            for row in rows:
                boundary = row["paid_until_ms"]
                grace = (
                    boundary
                    and not row["cancel_at_period_end"]
                    and now < boundary + 7 * DAY_MS
                    and row["access_state"] == "paid"
                )
                access = "grace" if grace else None
                expiry = boundary + 7 * DAY_MS if grace else row["access_until_ms"]
                connection.execute(
                    """
                    UPDATE billing_accounts SET access_state = ?, access_until_ms = ?,
                        revision = revision + 1 WHERE account_id = ?
                    """,
                    (access, expiry, row["account_id"]),
                )
                self.apply_plan(connection, row["account_id"], access)
        if incomplete:
            raise DatabaseBusy
