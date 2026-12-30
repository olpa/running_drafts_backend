import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from running_drafts.cli import run
from running_drafts.support import Finding, run_check


def test_repeated_finding_preserves_closed_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "support.sqlite3"
    command = ["support", "--database", str(path)]

    def list_tickets(status: str) -> list[dict]:
        capsys.readouterr()
        assert run([*command, "list", "--status", status]) == 0
        return [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    run_check(path, "example", lambda: [Finding("period-1", "Original title", {"count": 1})])
    (original,) = list_tickets("open")
    assert original["created_at"]
    ticket_id = str(original["id"])
    assert run([*command, "close", ticket_id, "--comment", "Operator resolved it"]) == 0

    run_check(path, "example", lambda: [Finding("period-1", "New title", {"count": 2})])
    assert list_tickets("open") == []
    assert list_tickets("all") == [original | {"status": "done", "comment": "Operator resolved it"}]

    assert run([*command, "reopen", ticket_id]) == 0
    assert list_tickets("open") == [original | {"comment": "Operator resolved it"}]


def test_run_marker_preserves_last_success_after_failure_and_interruption(tmp_path: Path) -> None:
    path = tmp_path / "support.sqlite3"
    command = ["support", "--database", str(path)]
    assert run([*command, "run", "noop"]) == 0

    def marker() -> sqlite3.Row:
        with closing(sqlite3.connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute("SELECT * FROM latest_runs").fetchone()

    success = marker()
    assert success["started_at"] <= success["completed_at"]
    assert success["outcome"] == "success"
    assert success["last_succeeded_at"] == success["completed_at"]

    def fail() -> tuple[Finding, ...]:
        raise RuntimeError("check failed")

    with pytest.raises(RuntimeError, match="check failed"):
        run_check(path, "noop", fail)
    failure = marker()
    assert failure["started_at"] <= failure["completed_at"]
    assert failure["outcome"] == "failed"
    assert failure["last_succeeded_at"] == success["last_succeeded_at"]

    def interrupt() -> tuple[Finding, ...]:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_check(path, "noop", interrupt)
    interrupted = marker()
    assert interrupted["started_at"] > failure["completed_at"]
    for field in ("completed_at", "outcome", "last_succeeded_at"):
        assert interrupted[field] == failure[field]
    assert run([*command, "list", "--status", "all"]) == 0
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM support_tickets").fetchone() == (0,)

    assert run([*command, "run", "noop"]) == 0
    assert marker()["outcome"] == "success"


def test_support_init_migrates_existing_run_data(tmp_path: Path) -> None:
    path = tmp_path / "support.sqlite3"
    previous_runs = [
        (
            "interrupted",
            "2026-12-29T04:00:00Z",
            "2026-12-29T03:00:00Z",
            "failed",
            "2026-12-29T02:00:00Z",
        ),
        ("first-attempt", "2026-12-29T04:00:00Z", None, None, None),
    ]
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """
            CREATE TABLE check_runs (
                check_name TEXT PRIMARY KEY,
                latest_started_at TEXT NOT NULL,
                latest_completed_at TEXT,
                latest_completion_status TEXT,
                last_succeeded_at TEXT
            )
            """
        )
        connection.executemany("INSERT INTO check_runs VALUES (?, ?, ?, ?, ?)", previous_runs)

    command = ["support", "--database", str(path), "init"]
    assert run(command) == 0
    assert run(command) == 0
    with closing(sqlite3.connect(path)) as connection:
        assert (
            connection.execute(
                "SELECT name, started_at, completed_at, outcome, last_succeeded_at FROM latest_runs"
            ).fetchall()
            == previous_runs
        )
        assert (
            connection.execute(
                "SELECT name FROM sqlite_schema WHERE name = 'check_runs'"
            ).fetchone()
            is None
        )
