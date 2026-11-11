"""SQLite persistence for the daily paper trading runner.

Three tables:
- state: arbitrary key/value strings (e.g. high-water mark, halt flag).
- positions: the current book, one row per open symbol.
- decisions: an append-only log of what the runner decided each run.

Prices are stored as TEXT, never REAL, so a Decimal round-trips exactly.
This module deals only in sqlite3 connections and plain primitives (str,
int, tuple) -- it must never import runner.book, to avoid a circular
import with run.py, which wires both together.
"""

import sqlite3
from collections.abc import Iterable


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


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO state (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )
    conn.commit()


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


def save_positions(conn: sqlite3.Connection, rows: Iterable[tuple]) -> None:
    """Replace the entire contents of the positions table with `rows`.

    Each row is (symbol, quantity, entry_price, invalidation_level, opened_at),
    all plain primitives -- prices as TEXT strings so a Decimal survives
    storage exactly. The caller is responsible for converting to/from any
    domain object (e.g. runner.book.Position).
    """
    conn.execute("DELETE FROM positions")
    conn.executemany(
        """
        INSERT INTO positions (symbol, quantity, entry_price, invalidation_level, opened_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        list(rows),
    )
    conn.commit()
