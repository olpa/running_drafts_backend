import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict, is_dataclass
from uuid import UUID, uuid4

import stripe
import uvicorn
from pydantic import ValidationError

from running_drafts.account_admin import (
    AccountAdministration,
    AccountNotFound,
    GrantIdConflict,
)
from running_drafts.allowances import Plan
from running_drafts.api import create_app
from running_drafts.billing import StripeBilling
from running_drafts.billing_admin import BillingAdministration, BillingAdminSettings
from running_drafts.billing_api import create_billing
from running_drafts.database import DatabaseBusy
from running_drafts.maintenance import MaintenanceError, incremental_vacuum
from running_drafts.migrations import MigrationError, migrate
from running_drafts.settings import DatabaseSettings, Settings
from running_drafts.stripe_reconciliation import StripeReconciliation
from running_drafts.structured_logging import LOGGING_CONFIG, write_event
from running_drafts.support import add_support_commands, run_support_command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="running-drafts")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    vacuum = commands.add_parser("incremental-vacuum")
    vacuum.add_argument("--pages", type=int, default=1_000)
    commands.add_parser("serve")
    add_support_commands(commands)
    commands.add_parser("reconcile-billing")
    billing_commands = {
        "billing-inspect": "Print the Account's locally stored billing state.",
        "billing-reconcile": "Check the saved subscription in Stripe and apply the resulting Plan.",
        "billing-link": "Set or replace the local Stripe link without changing the Plan.",
        "billing-unlink": "Remove the local link and preserve the Plan and Stripe renewal.",
        "billing-set-plan": "Set the Plan on an Account with no Stripe link.",
    }
    for name, description in billing_commands.items():
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument(
            "--account-id",
            type=UUID,
            required=True,
            help="Running Drafts Account UUID from account-find",
        )
        if name in {"billing-link", "billing-unlink", "billing-set-plan"}:
            command.add_argument(
                "--reason", type=_reason, required=True, help="Reason recorded in the operator log"
            )
        if name == "billing-link":
            command.add_argument(
                "--customer-id",
                type=_stripe_identifier("cus_"),
                required=True,
                help="Stripe Customer ID (cus_…) from Customer details in the Stripe Dashboard",
            )
            command.add_argument(
                "--subscription-id",
                type=_stripe_identifier("sub_"),
                required=True,
                help="Stripe Subscription ID (sub_…) from Billing → Subscriptions in Stripe",
            )
        if name == "billing-set-plan":
            command.add_argument("--plan", type=Plan, choices=list(Plan), required=True)
    find = commands.add_parser("account-find")
    find.add_argument("--json", action="store_true", help="Print detailed Account records as JSON")
    lookup = find.add_mutually_exclusive_group(required=True)
    lookup.add_argument("--email", help="Exact email, ignoring case")
    lookup.add_argument(
        "--name", help="Display name, ignoring case. Quote wildcards, such as 'fixture*'."
    )
    for name in ("allowance-grant-create", "allowance-grant-patch"):
        grant = commands.add_parser(name)
        grant.add_argument("--account-id", type=UUID, required=True)
        grant.add_argument("--grant-id", type=UUID, required=True)
        grant.add_argument("--stored-bytes", type=_nonnegative_int)
        grant.add_argument("--duration-ms", type=_nonnegative_int)
        grant.add_argument("--reason", required=True)
    remove = commands.add_parser("allowance-grant-remove")
    remove.add_argument("--account-id", type=UUID, required=True)
    remove.add_argument("--grant-id", type=UUID, required=True)
    remove.add_argument("--reason", required=True)
    downgrade_patch = commands.add_parser("downgrade-grant-patch")
    downgrade_patch.add_argument("--account-id", type=UUID, required=True)
    downgrade_patch.add_argument("--stored-bytes", type=_nonnegative_int, required=True)
    downgrade_patch.add_argument("--reason", required=True)
    downgrade_remove = commands.add_parser("downgrade-grant-remove")
    downgrade_remove.add_argument("--account-id", type=UUID, required=True)
    downgrade_remove.add_argument("--reason", required=True)
    for name in ("account-suspend", "account-reinstate"):
        account = commands.add_parser(name)
        account.add_argument("--account-id", type=UUID, required=True)
        account.add_argument("--reason", required=True)
    return parser


def _stripe_identifier(prefix: str):
    def parse(value: str) -> str:
        suffix = value.removeprefix(prefix)
        if (
            suffix == value
            or not suffix
            or not all(
                symbol.isascii() and (symbol.isalnum() or symbol == "_") for symbol in suffix
            )
        ):
            raise argparse.ArgumentTypeError(f"expected a Stripe ID starting with {prefix}")
        return value

    return parse


def _reason(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("reason must be nonempty")
    return value


def _nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def _json_value(value: object) -> object:
    if isinstance(value, UUID):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {name: _json_value(item) for name, item in asdict(value).items()}
    if isinstance(value, dict):
        return {str(name): _json_value(item) for name, item in value.items()}
    return value


def _admin(settings: DatabaseSettings) -> AccountAdministration:
    return AccountAdministration(
        settings.database_path,
        busy_timeout_ms=settings.database_busy_timeout_ms,
    )


def _write_admin_result(operation: str, account_id: UUID, reason: str, result: object) -> None:
    before = result.before
    after = result.after
    write_event(
        "account_administration_succeeded",
        actor="local_admin",
        operation=operation,
        eventId=str(uuid4()),
        accountId=str(account_id),
        before=_json_value(before),
        after=_json_value(after),
        reason=reason,
    )


def _run_billing_admin(arguments: argparse.Namespace) -> int:
    settings = BillingAdminSettings()
    administration = BillingAdministration(settings)
    account = arguments.account_id
    if arguments.command == "billing-inspect":
        write_event("billing_inspected", accountId=str(account), **administration.inspect(account))
        return 0
    if arguments.command == "billing-reconcile":
        target = administration.reconciliation_target(account)
        if target is None:
            write_event("billing_reconciled", accountId=str(account), outcome="no_stripe_link")
            return 0
        if settings.stripe_secret_key is None:
            raise RuntimeError("STRIPE_SECRET_KEY is required to reconcile a linked Account")
        client = stripe.StripeClient(
            settings.stripe_secret_key.get_secret_value(), max_network_retries=2
        )
        try:
            plan = StripeReconciliation(StripeBilling(settings, client)).reconcile_account(
                account, *target
            )
        except stripe.StripeError as error:
            code = error.code or type(error).__name__
            request = f", request {error.request_id}" if error.request_id else ""
            raise RuntimeError(
                f"Stripe could not verify the subscription ({code}{request})"
            ) from None
        write_event(
            "billing_reconciled",
            accountId=str(account),
            outcome="reconciled",
            plan=plan.value,
        )
        return 0
    if arguments.command == "billing-link":
        result = administration.attach(account, arguments.customer_id, arguments.subscription_id)
    elif arguments.command == "billing-unlink":
        result = administration.detach(account)
    else:
        result = administration.set_plan(account, arguments.plan)
    _write_admin_result(arguments.command, account, arguments.reason, result)
    return 0


def run(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    try:
        if arguments.command == "support":
            return run_support_command(arguments)
        if arguments.command == "migrate":
            version = migrate(DatabaseSettings())
            write_event("database_migrated", schema_version=version)
            return 0
        if arguments.command == "incremental-vacuum":
            result = incremental_vacuum(DatabaseSettings(), pages=arguments.pages)
            write_event(
                "database_incrementally_vacuumed",
                pagesBefore=result.pages_before,
                pagesAfter=result.pages_after,
                reclaimedPages=result.reclaimed_pages,
            )
            return 0
        if arguments.command == "reconcile-billing":
            billing = create_billing(Settings())
            if billing is None:
                raise RuntimeError("Stripe billing is disabled")
            try:
                StripeReconciliation(billing).reconcile_due()
            except DatabaseBusy:
                raise RuntimeError("Some billing Accounts need a reconciliation retry") from None
            write_event("billing_reconciliation_completed")
            return 0
        if arguments.command.startswith("billing-"):
            return _run_billing_admin(arguments)
        if arguments.command == "serve":
            settings = Settings()
            uvicorn.run(
                create_app(settings),
                host=settings.server_host,
                port=settings.server_port,
                workers=1,
                log_config=LOGGING_CONFIG,
            )
            return 0
        settings = DatabaseSettings()
        administration = _admin(settings)
        if arguments.command == "account-find":
            accounts = administration.find_accounts(email=arguments.email, name=arguments.name)
            if not arguments.json:
                for account in accounts:
                    print(f"{account['accountId']}\t{account['email'] or ''}")
                return 0
            write_event(
                "accounts_found",
                **(
                    {"email": arguments.email}
                    if arguments.email is not None
                    else {"name": arguments.name}
                ),
                accountIds=[account["accountId"] for account in accounts],
                accounts=accounts,
            )
            return 0
        if arguments.command == "allowance-grant-create":
            result = administration.create_grant(
                arguments.account_id,
                arguments.grant_id,
                stored_bytes=arguments.stored_bytes or 0,
                duration_ms=arguments.duration_ms or 0,
            )
        elif arguments.command == "allowance-grant-patch":
            result = administration.patch_grant(
                arguments.account_id,
                arguments.grant_id,
                stored_bytes=arguments.stored_bytes,
                duration_ms=arguments.duration_ms,
            )
        elif arguments.command == "allowance-grant-remove":
            result = administration.remove_grant(arguments.account_id, arguments.grant_id)
        elif arguments.command == "downgrade-grant-patch":
            result = administration.patch_downgrade_grant(
                arguments.account_id,
                stored_bytes=arguments.stored_bytes,
            )
        elif arguments.command == "downgrade-grant-remove":
            result = administration.remove_downgrade_grant(arguments.account_id)
        elif arguments.command == "account-suspend":
            result = administration.suspend(arguments.account_id)
        elif arguments.command == "account-reinstate":
            result = administration.reinstate(arguments.account_id)
        else:
            raise AssertionError(f"unhandled command: {arguments.command}")
        _write_admin_result(
            arguments.command,
            arguments.account_id,
            arguments.reason,
            result,
        )
        return 0
    except (
        MaintenanceError,
        MigrationError,
        AccountNotFound,
        DatabaseBusy,
        GrantIdConflict,
        RuntimeError,
        ValidationError,
        OSError,
        sqlite3.Error,
    ) as error:
        failure = {"event": "command_failed", "error": str(error) or type(error).__name__}
        if arguments.command.startswith("billing-"):
            failure.update(operation=arguments.command, accountId=str(arguments.account_id))
            if hasattr(arguments, "reason"):
                failure["reason"] = arguments.reason
        print(json.dumps(failure, separators=(",", ":")), file=sys.stderr)
        return 1
    raise AssertionError(f"unhandled command: {arguments.command}")


def main() -> None:
    raise SystemExit(run())
