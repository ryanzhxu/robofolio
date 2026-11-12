"""The drawdown kill switch: the strategy's single safety mechanism.

Equity is tracked against a high-water mark; once it has fallen by the
configured limit (10%) or more, the strategy must stop trading until a
human clears the halt. Nothing in this module clears a halt -- that is a
manual operator procedure, deliberately not code.

`is_halted` is the one function every run depends on, and it must fail
closed: any exception while reading state -- a closed connection, a
missing table, a corrupt database -- is treated as "halted", never as
"not halted". Absence of a readable flag is not evidence of safety.
"""

import sqlite3
from decimal import Decimal

from runner import store

_HALT_FLAG_KEY = "halt_flag"
_HALT_REASON_KEY = "halt_reason"
_HIGH_WATER_MARK_KEY = "high_water_mark"


def drawdown(equity: Decimal, high_water_mark: Decimal) -> Decimal:
    """Fraction lost from the high-water mark, as a Decimal (e.g. 0.104 for 10.4%)."""
    return (high_water_mark - equity) / high_water_mark


def should_halt(equity: Decimal, high_water_mark: Decimal, limit: Decimal) -> bool:
    """True if drawdown from the high-water mark has reached `limit` (inclusive)."""
    return drawdown(equity, high_water_mark) >= limit


def is_halted(conn: sqlite3.Connection) -> bool:
    """True if the halt flag is set, or if its state cannot be read at all."""
    try:
        return store.get_state(conn, _HALT_FLAG_KEY) is not None
    except Exception:
        return True


def trip(conn: sqlite3.Connection, reason: str) -> None:
    """Set the halt flag permanently. Nothing in this codebase clears it.

    The flag and its reason are one fact and are written in one
    transaction. Two commits would be fail-safe -- a death between them
    leaves the strategy halted with no recorded reason -- but an operator
    facing a halt with no reason has nothing to investigate before
    clearing it, which is the one thing the sticky halt exists to force.
    """
    store.set_state_many(conn, ((_HALT_FLAG_KEY, "1"), (_HALT_REASON_KEY, reason)))


def read_high_water_mark(conn: sqlite3.Connection, default: Decimal) -> Decimal:
    value = store.get_state(conn, _HIGH_WATER_MARK_KEY)
    return Decimal(value) if value is not None else default


def update_high_water_mark(conn: sqlite3.Connection, equity: Decimal) -> Decimal:
    """Ratchet the high-water mark up to `equity` if it is higher; never down."""
    current = read_high_water_mark(conn, equity)
    new_mark = max(current, equity)
    store.set_state(conn, _HIGH_WATER_MARK_KEY, str(new_mark))
    return new_mark
