from uuid import UUID, uuid4

from pydantic import Field
from pydantic.types import SecretStr
from pydantic_settings import SettingsConfigDict

from running_drafts import clock
from running_drafts.account_admin import AccountAdministration, MutationResult
from running_drafts.allowances import Plan
from running_drafts.billing import billing_connection
from running_drafts.settings import DatabaseSettings


class BillingAdminSettings(DatabaseSettings):
    model_config = SettingsConfigDict(env_ignore_empty=True, hide_input_in_errors=True)

    stripe_secret_key: SecretStr | None = Field(default=None, validation_alias="STRIPE_SECRET_KEY")
    stripe_pro_price_id: str | None = Field(default=None, validation_alias="STRIPE_PRO_PRICE_ID")


class BillingAdministration:
    def __init__(self, settings: BillingAdminSettings) -> None:
        self.settings = settings

    @staticmethod
    def _plan(connection, account: UUID) -> str:
        AccountAdministration._require_account(connection, account)
        return connection.execute(
            "SELECT plan FROM users WHERE id = ?", (str(account),)
        ).fetchone()[0]

    @staticmethod
    def _link(connection, account: UUID) -> dict:
        row = connection.execute(
            """
            SELECT b.stripe_customer_id, a.stripe_subscription_id, a.stripe_session_id
            FROM billing_accounts b
            LEFT JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
            WHERE b.account_id = ?
            """,
            (str(account),),
        ).fetchone()
        return dict(row) if row else {}

    def inspect(self, account: UUID) -> dict:
        with billing_connection(self.settings) as connection:
            connection.execute("BEGIN")
            plan = self._plan(connection, account)
            billing = connection.execute(
                "SELECT * FROM billing_accounts WHERE account_id = ?", (str(account),)
            ).fetchone()
            attempts = connection.execute(
                """
                SELECT * FROM billing_checkout_attempts WHERE account_id = ?
                ORDER BY created_at_ms, id
                """,
                (str(account),),
            ).fetchall()
            return {
                "plan": plan,
                "billingAccount": dict(billing) if billing else None,
                "checkoutAttempts": [dict(row) for row in attempts],
            }

    def reconciliation_target(self, account: UUID) -> tuple[str, str] | None:
        with billing_connection(self.settings) as connection:
            AccountAdministration._require_account(connection, account)
            row = connection.execute(
                """
                SELECT b.stripe_customer_id, a.id, a.stripe_session_id, a.stripe_subscription_id
                FROM billing_accounts b
                LEFT JOIN billing_checkout_attempts a ON a.id = b.current_attempt_id
                WHERE b.account_id = ?
                """,
                (str(account),),
            ).fetchone()
        if not row or not any(
            row[name]
            for name in ("stripe_customer_id", "stripe_session_id", "stripe_subscription_id")
        ):
            return None
        if not row["stripe_customer_id"] or not row["stripe_subscription_id"]:
            raise RuntimeError("The Stripe link requires both a Customer ID and Subscription ID")
        return row["id"], row["stripe_subscription_id"]

    def set_plan(self, account: UUID, plan: Plan) -> MutationResult[Plan]:
        with billing_connection(self.settings, write=True) as connection:
            if any(self._link(connection, account).values()):
                raise RuntimeError("Detach the Stripe link before setting the Plan")
            return AccountAdministration.apply_plan(connection, account, plan)

    @staticmethod
    def _detach(connection, account: UUID) -> None:
        connection.execute(
            """
            UPDATE billing_checkout_attempts SET state = 'closed', stripe_subscription_id = NULL
            WHERE id = (SELECT current_attempt_id FROM billing_accounts WHERE account_id = ?)
            """,
            (str(account),),
        )
        connection.execute(
            """
            UPDATE billing_accounts SET stripe_customer_id = NULL, current_attempt_id = NULL,
                access_state = NULL, access_until_ms = NULL, paid_until_ms = NULL,
                paid_invoice_id = NULL, refund_pending = 0, cancel_at_period_end = 0,
                revision = revision + 1
            WHERE account_id = ?
            """,
            (str(account),),
        )

    def detach(self, account: UUID) -> MutationResult[dict]:
        with billing_connection(self.settings, write=True) as connection:
            AccountAdministration._require_account(connection, account)
            before = self._link(connection, account)
            if any(before.values()):
                self._detach(connection, account)
            return MutationResult(before, self._link(connection, account))

    def attach(self, account: UUID, customer: str, subscription: str) -> MutationResult[dict]:
        with billing_connection(self.settings, write=True) as connection:
            AccountAdministration._require_account(connection, account)
            before = self._link(connection, account)
            if (
                before.get("stripe_customer_id") == customer
                and before.get("stripe_subscription_id") == subscription
            ):
                return MutationResult(before, before)

            conflicts = connection.execute(
                """
                SELECT account_id, 'Customer' AS kind FROM billing_accounts
                WHERE stripe_customer_id = ? AND account_id != ?
                UNION ALL
                SELECT account_id, 'Subscription' AS kind FROM billing_checkout_attempts
                WHERE stripe_subscription_id = ? AND account_id != ?
                """,
                (customer, str(account), subscription, str(account)),
            ).fetchall()
            if conflicts:
                details = ", ".join(
                    f"{row['kind']} linked to Account {row['account_id']}" for row in conflicts
                )
                raise RuntimeError(details)

            price = self.settings.stripe_pro_price_id
            if not price:
                raise RuntimeError(
                    "STRIPE_PRO_PRICE_ID is required to attach a Stripe subscription"
                )
            connection.execute(
                "INSERT INTO billing_accounts(account_id) VALUES (?) ON CONFLICT DO NOTHING",
                (str(account),),
            )
            self._detach(connection, account)
            # Release this Account's earlier reference before assigning the new current link.
            connection.execute(
                "UPDATE billing_checkout_attempts SET stripe_subscription_id = NULL "
                "WHERE account_id = ? AND stripe_subscription_id = ?",
                (str(account), subscription),
            )
            attempt = str(uuid4())
            connection.execute(
                """
                INSERT INTO billing_checkout_attempts
                    (id, account_id, created_at_ms, price_id, terms_version,
                     stripe_subscription_id, state, operator_repaired)
                VALUES (?, ?, ?, ?, 'operator-assumed', ?, 'processing', 1)
                """,
                (attempt, str(account), clock.utc_milliseconds(), price, subscription),
            )
            connection.execute(
                """
                UPDATE billing_accounts SET stripe_customer_id = ?, current_attempt_id = ?
                WHERE account_id = ?
                """,
                (customer, attempt, str(account)),
            )
            return MutationResult(before, self._link(connection, account))
