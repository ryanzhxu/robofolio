"""SQLite persistence for the daily paper trading runner.

Three tables:
- state: arbitrary key/value strings (e.g. high-water mark, halt flag).
- positions: the current book, one row per open symbol.
- decisions: an append-only log of what the runner decided each run.

Prices are stored as TEXT, never REAL, so a Decimal round-trips exactly.
This module deals only in sqlite3 connections and plain primitives (str,
int, tuple) -- it must never import runner.book, to avoid a circular
import with run.py, which wires both together.

The book is cash plus positions, and the two live in different tables, so
`save_book` writes both in **one** transaction. Splitting them across two
commits would let a process death between the commits leave new positions
durable alongside the old, pre-trade cash figure -- an error in the
opposite direction from the solvency invariant, which the negative-cash
guard therefore cannot see, and which no later run can detect because
reconciliation compares positions only. `save_book` is deliberately the
only writer of the positions table, so that split cannot be reintroduced
by calling a lower-level helper.
"""

import sqlite3
from collections.abc import Iterable, Sequence

# The state key holding the strategy's uninvested cash. It lives here
# rather than in run.py because `save_book` is the only writer of it and
# the state table's schema is this module's to own.
UNINVESTED_KEY = "uninvested"


def connect(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(db_path)


def init_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS positions (
            symbol TEXT PRIMARY KEY,
            quantity INTEGER,
            entry_price TEXT,
            invalidation_level TEXT,
            opened_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY,
            run_date TEXT,
            symbol TEXT,
            assessment TEXT,
            action TEXT,
            detail TEXT,
            created_at TEXT
        )
        """
    )
    conn.commit()


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


_UPSERT_STATE = """
    INSERT INTO state (key, value) VALUES (?, ?)
    ON CONFLICT(key) DO UPDATE SET value = excluded.value
"""


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    set_state_many(conn, ((key, value),))


def set_state_many(conn: sqlite3.Connection, items: Iterable[tuple[str, str]]) -> None:
    """Write several state rows in one transaction, or none of them.

    Callers that write a pair of rows describing one fact -- the halt flag
    and the reason it tripped -- must not leave half of it behind.
    """
    try:
        for key, value in items:
            conn.execute(_UPSERT_STATE, (key, value))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def log_decision(
    conn: sqlite3.Connection,
    run_date: str,
    symbol: str,
    assessment: str,
    action: str,
    detail: str,
) -> None:
    conn.execute(
        """
        INSERT INTO decisions (run_date, symbol, assessment, action, detail, created_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        """,
        (run_date, symbol, assessment, action, detail),
    )
    conn.commit()


def load_positions(conn: sqlite3.Connection) -> tuple[tuple, ...]:
    rows = conn.execute(
        "SELECT symbol, quantity, entry_price, invalidation_level, opened_at FROM positions"
    ).fetchall()
    return tuple(tuple(row) for row in rows)


def save_book(
    conn: sqlite3.Connection, position_rows: Iterable[Sequence], uninvested: str
) -> None:
    """Replace the positions table and the uninvested-cash row, atomically.

    Each row is (symbol, quantity, entry_price, invalidation_level, opened_at),
    all plain primitives -- prices as TEXT strings so a Decimal survives
    storage exactly. The caller is responsible for converting to/from any
    domain object (e.g. runner.book.Position).

    Positions and cash are two halves of one book, so they commit together
    or not at all. On any failure the transaction is rolled back and the
    exception propagates -- the caller must never be told the book was
    saved when only half of it landed.
    """
    try:
        conn.execute("DELETE FROM positions")
        conn.executemany(
            """
            INSERT INTO positions (symbol, quantity, entry_price, invalidation_level, opened_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            [tuple(row) for row in position_rows],
        )
        conn.execute(_UPSERT_STATE, (UNINVESTED_KEY, uninvested))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
