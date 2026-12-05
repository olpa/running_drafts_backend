import sqlite3
from uuid import UUID


def record_terms_acceptance(
    connection: sqlite3.Connection,
    account_id: UUID,
    *,
    terms_date: str,
    accepted_at_ms: int,
) -> None:
    connection.execute(
        "UPDATE users SET accepted_terms_date = ?, terms_accepted_at_ms = ? WHERE id = ?",
        (terms_date, accepted_at_ms, str(account_id)),
    )
    connection.execute(
        "UPDATE application_sessions SET accepted_terms_date = ? WHERE account_id = ?",
        (terms_date, str(account_id)),
    )
