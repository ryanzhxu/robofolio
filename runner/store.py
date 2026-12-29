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
reconciliation compares positions only. `save_book` and the
`save_settlement` it calls are deliberately the only writers of the
positions table, so that split cannot be reintroduced by calling a
lower-level helper.
"""

import os
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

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
    # Execution metrics. Added 2026-11-30, additively: `CREATE TABLE IF NOT
    # EXISTS` runs on every invocation, so a live database picks these up on
    # its next run without a migration step.
    #
    # Nothing in a decision reads either table. They exist because the run
    # already holds these numbers and then threw them away: the quote, the
    # limit and the fill were only ever text in `runner.log`, the commission
    # was applied to cash and forgotten, and a closed position's row is
    # *deleted*, which is where realised P&L went to die. Every performance
    # figure had to be reconstructed by hand from cash plus marks.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fills (
            id INTEGER PRIMARY KEY,
            run_date TEXT,
            symbol TEXT,
            side TEXT,              -- BUY | SELL
            ref TEXT,
            quoted_price TEXT,      -- the decision quote the limit came from
            limit_price TEXT,       -- what was sent
            fill_price TEXT,        -- what came back
            fill_source TEXT,       -- broker | limit_fallback | simulated
            quantity INTEGER,
            commission TEXT,
            entry_price TEXT,       -- closes only, so the trade survives the
            realized_pnl TEXT,      -- position row being deleted
            created_at TEXT
        )
        """
    )
    # One row per session, keyed by run_date so the two halves can be
    # written independently: the mark when equity is computed, the outcome
    # when the run returns. A skipped day gets the outcome half only.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
            run_date TEXT PRIMARY KEY,
            status TEXT,
            actions_taken INTEGER,
            detail TEXT,
            equity TEXT,
            high_water_mark TEXT,
            uninvested TEXT,
            positions INTEGER,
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


def log_fill(
    conn: sqlite3.Connection,
    run_date: str,
    symbol: str,
    side: str,
    ref: str,
    quoted_price: Any,
    limit_price: Any,
    fill_price: Any,
    fill_source: str,
    quantity: int,
    commission: Any,
    entry_price: Any = None,
    realized_pnl: Any = None,
) -> None:
    """Record one order's quote, limit and fill.

    Decimals are stored as TEXT, the same choice the rest of this schema
    makes: a float would reintroduce the rounding the book is careful to
    avoid, and these rows exist to be compared against each other at
    basis-point scale.

    `fill_source` is the column that makes the table trustworthy.
    `limit_fallback` means the broker reported no execution and the book
    recorded the limit instead -- a worst case, not a price paid -- which
    is exactly the drift that cost $31.75 on the first live day. Without
    the flag those rows would be indistinguishable from real fills and
    would bias any measurement of what the offset actually costs.
    """
    conn.execute(
        """
        INSERT INTO fills (
            run_date, symbol, side, ref, quoted_price, limit_price,
            fill_price, fill_source, quantity, commission, entry_price,
            realized_pnl, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """,
        (
            run_date, symbol, side, ref,
            _text(quoted_price), _text(limit_price), _text(fill_price),
            fill_source, quantity, _text(commission),
            _text(entry_price), _text(realized_pnl),
        ),
    )
    conn.commit()


def log_run_mark(
    conn: sqlite3.Connection,
    run_date: str,
    equity: Any,
    high_water_mark: Any,
    uninvested: Any,
    positions: int,
) -> None:
    """The measurement half of a session's row, written when equity is known."""
    conn.execute(
        """
        INSERT INTO runs (run_date, equity, high_water_mark, uninvested,
                          positions, created_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(run_date) DO UPDATE SET
            equity=excluded.equity,
            high_water_mark=excluded.high_water_mark,
            uninvested=excluded.uninvested,
            positions=excluded.positions
        """,
        (run_date, _text(equity), _text(high_water_mark), _text(uninvested), positions),
    )
    conn.commit()


def log_run_outcome(
    conn: sqlite3.Connection,
    run_date: str,
    status: str,
    actions_taken: int,
    detail: str,
) -> None:
    """The outcome half, written when the run returns.

    Separate from `log_run_mark` and upserting on `run_date` because the
    two are known at different moments and not every session reaches both.
    A day that skips as a non-trading day never computes equity; it still
    has to leave a row, or the series silently omits the days nothing
    happened and a gap becomes indistinguishable from a missed run.
    """
    conn.execute(
        """
        INSERT INTO runs (run_date, status, actions_taken, detail, created_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT(run_date) DO UPDATE SET
            status=excluded.status,
            actions_taken=excluded.actions_taken,
            detail=excluded.detail
        """,
        (run_date, status, actions_taken, detail),
    )
    conn.commit()


def _text(value: Any) -> str | None:
    """A Decimal as TEXT, preserving None rather than writing "None"."""
    return None if value is None else str(value)


def load_positions(conn: sqlite3.Connection) -> tuple[tuple, ...]:
    rows = conn.execute(
        "SELECT symbol, quantity, entry_price, invalidation_level, opened_at FROM positions"
    ).fetchall()
    return tuple(tuple(row) for row in rows)


def peer_positions(paths: Iterable[str]) -> dict[str, int]:
    """Summed {symbol: quantity} across every box-mate arm's book.

    Opened read-only through sqlite3's `mode=ro` URI -- that is the whole
    no-write guarantee, not a `connect()` call paired with discipline this
    function would then have to uphold by never issuing a write.

    A path that has never been written -- the box-mate has never run, as
    on first deploy -- contributes nothing rather than raising; failing
    closed on a merely-absent peer would halt both arms before either has
    traded. A path that exists but cannot be opened (corrupt, wrong
    permissions) does raise, because `mode=ro` reports both cases as the
    same `OperationalError` and only the existence check above tells them
    apart.
    """
    totals: dict[str, int] = {}
    for path in paths:
        if not os.path.exists(path):
            continue
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT symbol, quantity FROM positions WHERE quantity != 0"
            ).fetchall()
        finally:
            conn.close()
        for symbol, quantity in rows:
            totals[symbol] = totals.get(symbol, 0) + quantity
    return totals


@dataclass(frozen=True)
class FillCorrection:
    """What a `fills` row should have said, now that the broker has."""

    ref: str
    quantity: int
    price: Any
    commission: Any
    source: str
    realized_pnl: Any


def recorded_fills(conn: sqlite3.Connection) -> dict[str, tuple]:
    """{ref: (symbol, side, quantity, fill_price, fill_source, commission,
    entry_price)} for every order this book has a row for."""
    rows = conn.execute(
        "SELECT ref, symbol, side, quantity, fill_price, fill_source, commission,"
        " entry_price FROM fills WHERE ref IS NOT NULL"
    ).fetchall()
    return {row[0]: tuple(row[1:]) for row in rows}


def correct_fill(conn: sqlite3.Connection, fix: FillCorrection) -> None:
    """Rewrite one `fills` row. Does not commit: a corrected row and the cash
    it accounts for must land together, so the caller owns the transaction."""
    conn.execute(
        "UPDATE fills SET quantity = ?, fill_price = ?, commission = ?,"
        " fill_source = ?, realized_pnl = ? WHERE ref = ?",
        (fix.quantity, _text(fix.price), _text(fix.commission), fix.source,
         _text(fix.realized_pnl), fix.ref),
    )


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
    save_settlement(conn, (), position_rows, uninvested)


def save_settlement(
    conn: sqlite3.Connection,
    corrections: Iterable[FillCorrection],
    position_rows: Iterable[Sequence],
    uninvested: str,
) -> None:
    """`save_book`, plus the `fills` rows that explain the change.

    One transaction, because a settlement is found by comparing those rows
    with the broker: cash saved beside an uncorrected row would be credited
    again on the next run.
    """
    try:
        for fix in corrections:
            correct_fill(conn, fix)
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
