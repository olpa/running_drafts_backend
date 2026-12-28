import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import stripe

from running_drafts import clock
from running_drafts.database import DatabaseBusy, existing_connection, is_busy_error
from running_drafts.problems import ProblemException
from running_drafts.settings import DatabaseSettings, Settings

DAY_MS = 86_400_000


class CheckoutAttemptChanged(DatabaseBusy):
    """The current Checkout attempt changed while contacting Stripe."""


def billing_problem(status: int, code: str, message: str) -> ProblemException:
    return ProblemException(status=status, code=code, title=message, detail=message)


@contextmanager
def billing_connection(
    settings: DatabaseSettings, *, write: bool = False
) -> Iterator[sqlite3.Connection]:
    try:
        with existing_connection(
            settings.database_path,
            busy_timeout_ms=settings.database_busy_timeout_ms,
        ) as connection:
            connection.row_factory = sqlite3.Row
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write:
                connection.commit()
    except sqlite3.OperationalError as error:
        if is_busy_error(error):
            raise DatabaseBusy from error
        raise


class StripeBilling:
    def __init__(self, settings: DatabaseSettings, client: stripe.StripeClient) -> None:
        self.settings = settings
        self.stripe = client.v1

    def connection(self, *, write: bool = False):
        return billing_connection(self.settings, write=write)

    def detach_customer(self, customer_id: str) -> None:
        with self.connection(write=True) as connection:
            detached = connection.execute(
                """
                UPDATE billing_accounts SET stripe_customer_id = NULL, revision = revision + 1,
                    cancel_at_period_end = CASE
                        WHEN paid_until_ms IS NOT NULL AND access_state IS NOT NULL THEN 1
                        ELSE cancel_at_period_end END
                WHERE stripe_customer_id = ? RETURNING current_attempt_id
                """,
                (customer_id,),
            ).fetchone()
            if detached:
                connection.execute(
                    "UPDATE billing_checkout_attempts SET state = 'closed' WHERE id = ?",
                    (detached["current_attempt_id"],),
                )


class Billing(StripeBilling):
    def __init__(self, settings: Settings, client: stripe.StripeClient) -> None:
        super().__init__(settings, client)
        self.settings = settings

    def capability(self, account: UUID) -> dict[str, bool | str]:
        with self.connection() as connection:
            row = connection.execute(
                """
                SELECT b.access_state, b.cancel_at_period_end, b.refund_pending,
                       b.refunded_invoice_id, b.paid_invoice_id, b.stripe_customer_id,
                       a.state, a.stripe_subscription_id
                FROM billing_accounts b
                LEFT JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
                WHERE b.account_id = ?
                """,
                (str(account),),
            ).fetchone()
        manageable = bool(row and row["stripe_subscription_id"] and row["state"] != "closed")
        return {
            "canUpgrade": not manageable
            and not bool(row and row["access_state"] and not row["stripe_customer_id"]),
            "canManageSubscription": manageable,
            "paymentStatus": (row["access_state"] or "none") if row else "none",
            "cancelAtPeriodEnd": bool(row and row["cancel_at_period_end"]),
            "refundPending": bool(row and row["refund_pending"]),
            "currentPeriodRefunded": bool(
                row
                and row["refunded_invoice_id"]
                and row["refunded_invoice_id"] == row["paid_invoice_id"]
            ),
        }

    @property
    def account_url(self) -> str:
        return f"{self.settings.public_editor_url}/account"

    def portal(self, account: UUID) -> str:
        with self.connection() as connection:
            row = connection.execute(
                """
                SELECT stripe_customer_id
                FROM billing_accounts b
                JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
                WHERE b.account_id = ? AND a.stripe_subscription_id IS NOT NULL
                  AND a.state != 'closed'
                """,
                (str(account),),
            ).fetchone()
        if not row:
            raise billing_problem(409, "subscription_unavailable", "No manageable subscription")
        return self.stripe.billing_portal.sessions.create(
            {
                "customer": row[0],
                "configuration": self.settings.stripe_portal_configuration_id,
                "return_url": self.account_url,
            }
        ).url

    def checkout(self, account: UUID) -> str:
        try:
            return self._checkout(account)
        except CheckoutAttemptChanged:
            return self._checkout(account)

    def _checkout(self, account: UUID) -> str:
        if self.capability(account)["canManageSubscription"]:
            raise billing_problem(409, "subscription_exists", "Manage the existing subscription")
        attempt, customer_id = self.reserve_attempt(account)
        if not customer_id:
            customer = self.stripe.customers.create(
                {"metadata": {"account_id": str(account)}},
                options={"idempotency_key": f"billing-customer-{attempt['id']}"},
            )
            with self.connection(write=True) as connection:
                linked = connection.execute(
                    """
                    UPDATE billing_accounts SET stripe_customer_id = COALESCE(stripe_customer_id, ?)
                    WHERE account_id = ? AND current_attempt_id = ?
                    RETURNING stripe_customer_id
                    """,
                    (customer.id, str(account), attempt["id"]),
                ).fetchone()
                if linked is None:
                    raise CheckoutAttemptChanged
                customer_id = linked[0]
        try:
            return self._checkout_session(account, attempt, customer_id)
        except stripe.InvalidRequestError as error:
            missing_customer = (
                error.code == "resource_missing" and error.param == "customer"
            ) or error.user_message == f"No such customer: '{customer_id}'"
            if not missing_customer:
                raise
            self.detach_customer(customer_id)
            raise CheckoutAttemptChanged from None

    def _checkout_session(self, account: UUID, attempt: sqlite3.Row, customer_id: str) -> str:
        if attempt["stripe_session_id"]:
            session = self.stripe.checkout.sessions.retrieve(attempt["stripe_session_id"])
            if session.status == "expired":
                self.close_open_attempt(attempt["id"])
                return self._checkout(account)
        else:
            now = clock.utc_milliseconds()
            expires_at = attempt["created_at_ms"] // 1000 + 23 * 3600
            if now // 1000 >= expires_at - 31 * 60:
                # The original call may have succeeded before its response was lost.
                # Recover the session by attempt ID before considering a replacement.
                if now // 1000 < expires_at:
                    raise billing_problem(409, "checkout_pending", "Checkout is being resolved")
                sessions = self.stripe.checkout.sessions.list({"customer": customer_id})
                session = next(
                    (
                        item
                        for item in sessions.auto_paging_iter()
                        if item.client_reference_id == attempt["id"]
                    ),
                    None,
                )
                if session is None or session.status == "expired":
                    self.close_open_attempt(attempt["id"])
                    return self._checkout(account)
            else:
                session = self.stripe.checkout.sessions.create(
                    {
                        "mode": "subscription",
                        "customer": customer_id,
                        "client_reference_id": attempt["id"],
                        "line_items": [{"price": attempt["price_id"], "quantity": 1}],
                        "consent_collection": {"terms_of_service": "required"},
                        "managed_payments": {"enabled": True},
                        "success_url": self.account_url,
                        "cancel_url": self.account_url,
                        "expires_at": expires_at,
                        "subscription_data": {"metadata": {"billing_attempt_id": attempt["id"]}},
                    },
                    options={"idempotency_key": f"billing-checkout-{attempt['id']}"},
                )
            with self.connection(write=True) as connection:
                connection.execute(
                    "UPDATE billing_checkout_attempts SET stripe_session_id = ? WHERE id = ?",
                    (session.id, attempt["id"]),
                )
        with self.connection() as connection:
            current = connection.execute(
                """
                SELECT 1 FROM billing_accounts
                WHERE account_id = ? AND current_attempt_id = ? AND stripe_customer_id = ?
                """,
                (str(account), attempt["id"], customer_id),
            ).fetchone()
        if current is None:
            raise CheckoutAttemptChanged
        if session.status != "open" or not session.url:
            raise billing_problem(409, "checkout_pending", "Checkout has already been submitted")
        return session.url

    def reserve_attempt(self, account: UUID) -> tuple[sqlite3.Row, str | None]:
        with self.connection(write=True) as connection:
            connection.execute(
                "INSERT INTO billing_accounts(account_id) VALUES (?) ON CONFLICT DO NOTHING",
                (str(account),),
            )
            billing = connection.execute(
                "SELECT * FROM billing_accounts WHERE account_id = ?", (str(account),)
            ).fetchone()
            if billing["access_state"] and not billing["stripe_customer_id"]:
                raise billing_problem(409, "plan_already_active", "Pro access is still active")
            attempt = connection.execute(
                "SELECT * FROM billing_checkout_attempts WHERE id = ?",
                (billing["current_attempt_id"],),
            ).fetchone()
            if attempt and attempt["state"] != "closed":
                if attempt["state"] != "open":
                    raise billing_problem(409, "subscription_exists", "Manage existing purchase")
                return attempt, billing["stripe_customer_id"]
            attempt = connection.execute(
                """
                INSERT INTO billing_checkout_attempts
                    (id, account_id, created_at_ms, price_id, terms_version, state)
                VALUES (?, ?, ?, ?, ?, 'open') RETURNING *
                """,
                (
                    str(uuid4()),
                    str(account),
                    clock.utc_milliseconds(),
                    self.settings.stripe_pro_price_id,
                    self.settings.paid_terms_version,
                ),
            ).fetchone()
            connection.execute(
                """
                UPDATE billing_accounts SET current_attempt_id = ?, revision = revision + 1,
                    access_state = NULL, access_until_ms = NULL, paid_until_ms = NULL,
                    paid_invoice_id = NULL, refunded_invoice_id = NULL, refund_pending = 0,
                    cancel_at_period_end = 0
                WHERE account_id = ?
                """,
                (attempt["id"], str(account)),
            )
            return attempt, billing["stripe_customer_id"]

    def close_open_attempt(self, attempt: str) -> None:
        with self.connection(write=True) as connection:
            connection.execute(
                """
                UPDATE billing_checkout_attempts SET state = 'closed'
                WHERE id = ? AND state = 'open'
                """,
                (attempt,),
            )


def provisional_expiry(first_received_ms: int) -> int:
    received = datetime.fromtimestamp(first_received_ms / 1000, UTC)
    try:
        anniversary = received.replace(year=received.year + 1)
    except ValueError:
        anniversary = received.replace(year=received.year + 1, day=28)
    return int(anniversary.timestamp() * 1000)
