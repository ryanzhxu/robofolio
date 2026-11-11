"""The strategy's own book: cash plus positions, tracked independently of the broker.

This module exists because the brokerage account's net liquidation value is
not a usable proxy for the strategy's equity. The paper account holds roughly
1,000,000 CAD; the strategy controls a 10,000 USD slice of it. The account
accrues interest on the balance the strategy does not touch, which drifts the
account's NAV by something like 7% of the allocation -- large enough to trip
a kill switch that fires at a 10% drawdown, even with zero real trading loss.

So the book here is pure in-memory arithmetic over Decimal: starting cash,
moved into positions by apply_buy, moved back to cash by apply_sell, marked
to market by equity(). It never reads account NAV, never makes a network
call, and has no knowledge that a broker exists.

All functions return new Book instances; nothing here mutates in place.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: int
    entry_price: Decimal
    invalidation_level: Decimal | None
    opened_at: str


@dataclass(frozen=True)
class Book:
    uninvested: Decimal
    positions: tuple[Position, ...]


def held_symbols(book: Book) -> tuple[str, ...]:
    """Symbols currently held, in position order."""
    return tuple(p.symbol for p in book.positions)


def equity(book: Book, prices: Mapping[str, Decimal]) -> Decimal:
    """Mark the book to market: uninvested cash plus each position at `prices`.

    Raises KeyError if a held symbol has no entry in `prices`. Valuing an
    unpriced position at zero would understate equity and could trip a kill
    switch spuriously; skipping it would overstate equity and mask a real
    loss. The caller decides what to do about a missing price.
    """
    total = book.uninvested
    for position in book.positions:
        total += prices[position.symbol] * position.quantity
    return total


def apply_buy(
    book: Book,
    symbol: str,
    quantity: int,
    fill_price: Decimal,
    commission: Decimal,
    invalidation_level: Decimal | None,
    opened_at: str,
) -> Book:
    """Move cash into a position for a filled buy.

    If `symbol` is already held, the existing and new quantities are
    combined and entry_price becomes the quantity-weighted average of the
    two fills. invalidation_level and opened_at are not touched for an
    existing position -- they describe the original entry.
    """
    cost = fill_price * quantity + commission
    uninvested = book.uninvested - cost

    existing = next((p for p in book.positions if p.symbol == symbol), None)
    if existing is None:
        new_position = Position(
            symbol=symbol,
            quantity=quantity,
            entry_price=fill_price,
            invalidation_level=invalidation_level,
            opened_at=opened_at,
        )
        positions = book.positions + (new_position,)
    else:
        combined_quantity = existing.quantity + quantity
        weighted_entry_price = (
            existing.entry_price * existing.quantity + fill_price * quantity
        ) / combined_quantity
        updated_position = Position(
            symbol=existing.symbol,
            quantity=combined_quantity,
            entry_price=weighted_entry_price,
            invalidation_level=existing.invalidation_level,
            opened_at=existing.opened_at,
        )
        positions = tuple(
            updated_position if p.symbol == symbol else p for p in book.positions
        )

    return Book(uninvested=uninvested, positions=positions)


def apply_sell(
    book: Book,
    symbol: str,
    quantity: int,
    fill_price: Decimal,
    commission: Decimal,
) -> Book:
    """Move proceeds of a filled sell back into cash.

    Reduces the held quantity for `symbol` by `quantity`; a position that
    reaches zero is dropped from the book entirely.

    Raises ValueError if `symbol` is not held, or if `quantity` exceeds the
    held quantity -- the book must never carry a negative position.
    """
    existing = next((p for p in book.positions if p.symbol == symbol), None)
    if existing is None:
        raise ValueError(f"cannot sell {symbol}: no position is held")
    if quantity > existing.quantity:
        raise ValueError(
            f"cannot sell {quantity} of {symbol}: only {existing.quantity} held"
        )

    proceeds = fill_price * quantity - commission
    uninvested = book.uninvested + proceeds

    remaining_quantity = existing.quantity - quantity
    if remaining_quantity == 0:
        positions = tuple(p for p in book.positions if p.symbol != symbol)
    else:
        updated_position = Position(
            symbol=existing.symbol,
            quantity=remaining_quantity,
            entry_price=existing.entry_price,
            invalidation_level=existing.invalidation_level,
            opened_at=existing.opened_at,
        )
        positions = tuple(
            updated_position if p.symbol == symbol else p for p in book.positions
        )

    return Book(uninvested=uninvested, positions=positions)
