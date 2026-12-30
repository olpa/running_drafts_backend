import argparse
import json
import os
import re
import runpy
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from typing import Any

from running_drafts.structured_logging import write_event

_SCHEMA = """
CREATE TABLE IF NOT EXISTS support_tickets (
    id INTEGER PRIMARY KEY,
    check_name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    title TEXT NOT NULL,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL,
    action_due_at TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    comment TEXT,
    UNIQUE (check_name, idempotency_key)
);
CREATE TABLE IF NOT EXISTS latest_runs (
    name TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    outcome TEXT CHECK (outcome IN ('success', 'failed')),
    last_succeeded_at TEXT
);
"""


@dataclass(frozen=True)
class Finding:
    idempotency_key: str
    title: str
    details: dict[str, Any]
    action_due_at: str | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        with connection:
            connection.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            if connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'check_runs'"
            ).fetchone():
                connection.execute(
                    """
                    INSERT INTO latest_runs
                        (name, started_at, completed_at, outcome, last_succeeded_at)
                    SELECT check_name, latest_started_at, latest_completed_at,
                           latest_completion_status, last_succeeded_at
                    FROM check_runs
                    """
                )
                connection.execute("DROP TABLE check_runs")
    except BaseException:
        connection.close()
        raise
    return connection


def _record_findings(
    connection: sqlite3.Connection, check_name: str, findings: Iterable[Finding]
) -> None:
    for finding in findings:
        connection.execute(
            """
            INSERT INTO support_tickets
                (check_name, idempotency_key, title, details, created_at, action_due_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (check_name, idempotency_key) DO NOTHING
            """,
            (
                check_name,
                finding.idempotency_key,
                finding.title,
                json.dumps(finding.details),
                _now(),
                finding.action_due_at,
            ),
        )


def run_check(path: Path, check_name: str, check: Callable[[], Iterable[Finding]]) -> None:
    # A process exit releases the lock, so a killed run cannot block later checks.
    with path.with_name(path.name + ".lock").open("a") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another support check is running") from None
        with closing(_connect(path)) as connection:
            _run_check(connection, check_name, check)


def _run_check(
    connection: sqlite3.Connection, check_name: str, check: Callable[[], Iterable[Finding]]
) -> None:
    started = _now()
    write_event("support_check_started", check=check_name, timestamp=started)
    with connection:
        connection.execute(
            """
            INSERT INTO latest_runs (name, started_at) VALUES (?, ?)
            ON CONFLICT (name) DO UPDATE SET started_at = excluded.started_at
            """,
            (check_name, started),
        )

    try:
        findings = tuple(check())
        with connection:
            _record_findings(connection, check_name, findings)
            completed = _now()
            connection.execute(
                """
                UPDATE latest_runs
                SET completed_at = ?, outcome = 'success',
                    last_succeeded_at = ?
                WHERE name = ?
                """,
                (completed, completed, check_name),
            )
    except Exception:
        completed = _now()
        write_event(
            "support_check_completed", check=check_name, timestamp=completed, status="failed"
        )
        with connection:
            connection.execute(
                """
                UPDATE latest_runs SET completed_at = ?, outcome = 'failed'
                WHERE name = ?
                """,
                (completed, check_name),
            )
        raise
    write_event("support_check_completed", check=check_name, timestamp=completed, status="success")


def _task_path(name: str) -> Path:
    if re.fullmatch(r"[a-z][a-z0-9_-]*", name) is None:
        raise RuntimeError(f"invalid support task name: {name!r}")
    configured_directory = os.environ.get("CRON_OPS_TASKS_DIR")
    directory = (
        Path(configured_directory)
        if configured_directory
        else Path(__file__).resolve().parents[3] / "cron-ops" / "tasks"
    )
    path = directory / f"{name}.py"
    if not path.is_file():
        raise RuntimeError(f"unknown support task: {name}")
    return path


def _run_task(path: Path) -> Iterable[Finding]:
    task = runpy.run_path(str(path)).get("run")
    if not callable(task):
        raise RuntimeError(f"support task {path.name} must define run()")
    return task()


def add_support_commands(commands: argparse._SubParsersAction) -> None:
    support = commands.add_parser("support", help="Run checks and manage support tickets")
    support.add_argument(
        "--database",
        type=Path,
        default=os.environ.get("SUPPORT_DATABASE_PATH"),
        help="Support SQLite path (defaults to SUPPORT_DATABASE_PATH)",
    )
    actions = support.add_subparsers(dest="action", required=True)
    actions.add_parser("init", help="Initialize the support database")
    actions.add_parser("run").add_argument("check_name")
    actions.add_parser("list").add_argument(
        "--status", choices=("open", "done", "all"), default="open"
    )
    for action in ("close", "reopen"):
        ticket = actions.add_parser(action)
        ticket.add_argument("ticket_id", type=int)
        ticket.add_argument("--comment")


def run_support_command(arguments: argparse.Namespace) -> int:
    path = arguments.database
    if path is None:
        raise RuntimeError("set SUPPORT_DATABASE_PATH or pass support --database")
    if arguments.action == "run":
        task_path = _task_path(arguments.check_name)
        run_check(path, arguments.check_name, lambda: _run_task(task_path))
        return 0
    with closing(_connect(path)) as connection:
        if arguments.action == "init":
            write_event("support_database_initialized")
            return 0
        if arguments.action == "list":
            tickets = connection.execute(
                "SELECT * FROM support_tickets WHERE status = ? OR ? = 'all' ORDER BY id",
                (arguments.status, arguments.status),
            )
            for ticket in tickets:
                item = dict(ticket)
                item["details"] = json.loads(item["details"])
                print(json.dumps(item))
            return 0
        status = "done" if arguments.action == "close" else "open"
        with connection:
            result = connection.execute(
                """
                UPDATE support_tickets SET status = ?, comment = COALESCE(?, comment)
                WHERE id = ?
                """,
                (status, arguments.comment, arguments.ticket_id),
            )
            if result.rowcount == 0:
                raise RuntimeError(f"support ticket {arguments.ticket_id} was not found")
        write_event("support_ticket_status_changed", ticket_id=arguments.ticket_id, status=status)
        return 0
