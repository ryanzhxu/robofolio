"""Decision logic and position sizing: the only module that turns a signal into a trade.

Everything upstream (signals.py, book.py) gathers facts; everything
downstream (run.py) executes. This module is pure -- no network, no
database, no clock -- so the decision table can be tested exhaustively
against plain values.

`decide` evaluates in a fixed order, and each step can short-circuit the
rest:

1. An assessment outside `signals.KNOWN_ASSESSMENTS` -> never trade. The
   screening service is external and not trusted to only ever send the six
   documented values.
2. A missing price -> never trade. There is nothing to size a position
   against.
3. A held position whose invalidation_level has been breached -> close,
   regardless of what today's assessment says. This sits above the
   assessment table deliberately: an `avoid` signal or a portfolio-wide
   drawdown are not the only ways out of a bad position.
4. Otherwise, the assessment decision table.

`size_position` is the only place allocation math happens, and it is the
sole thing preventing this strategy from sizing a trade off the paper
account's ~1,000,000 CAD balance instead of its 10,000 USD allocation.
Fractional shares are never used.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from runner.book import Book
from runner.config import Config
from runner.signals import KNOWN_ASSESSMENTS, EntrySignal


@dataclass(frozen=True)
class Action:
    symbol: str
    kind: str  # "open" | "close" | "none"
    quantity: int
    limit_price: Decimal | None
    reason: str


def assess_set(held: Iterable[str], screened: Iterable[str]) -> list[str]:
    """Symbols that need a decision today: everything held plus everything screened.

    A held symbol that has fallen out of today's screen still needs an
    `avoid`/hold decision, so it stays in the set even though the screener
    no longer surfaces it.

    **The order is load-bearing, not cosmetic.** The screener returns its
    results ranked by `opportunity_score`, and with 20 candidates against a
    5-position cap either the cap or the settled-cash guard binds on
    essentially every active day -- so the order of this list is what
    decides which opens actually get taken. Sorting it would replace the
    designed selection rule with one based on how a ticker is spelled, and
    the dry-run would then be measuring a different strategy than the one
    described. Screened names therefore keep the order the screener
    returned them in.

    Held names absent from today's screen have no rank and come first.
    They can only ever produce an exit, which neither consumes cash nor
    competes for a slot, so leading with them changes no outcome and keeps
    an exit from being buried below twenty ranked candidates in the log.
    """
    screened_order = list(dict.fromkeys(screened))
    on_screen = set(screened_order)
    unranked_holdings = [s for s in dict.fromkeys(held) if s not in on_screen]
    return unranked_holdings + screened_order


def size_position(per_position_usd: Decimal, price: Decimal) -> int:
    """Whole shares `per_position_usd` buys at `price`, floored, never fractional.

    Returns 0 for a zero or negative price rather than dividing by it --
    bad price data must size to nothing, not raise.
    """
    if price <= 0:
        return 0
    return int(per_position_usd // price)


def decide(signal: EntrySignal, bk: Book, cfg: Config, price: Decimal | None) -> Action:
    symbol = signal.symbol

    if signal.assessment not in KNOWN_ASSESSMENTS:
        return Action(symbol, "none", 0, None, f"unrecognised assessment: {signal.assessment!r}")

    if price is None:
        return Action(symbol, "none", 0, None, "no current price available")

    held_position = next((p for p in bk.positions if p.symbol == symbol), None)
    held = held_position is not None

    if held and held_position.invalidation_level is not None and price <= held_position.invalidation_level:
        return Action(symbol, "close", held_position.quantity, price, "invalidation level breached")

    if signal.assessment == "buy_now":
        if held:
            return Action(symbol, "none", 0, None, "already held")
        if len(bk.positions) >= cfg.max_positions:
            return Action(symbol, "none", 0, None, "at position cap")
        quantity = size_position(cfg.per_position_usd, price)
        if quantity == 0:
            return Action(symbol, "none", 0, None, "price exceeds per-position allocation")
        return Action(symbol, "open", quantity, price, signal.reason)

    if signal.assessment == "avoid":
        if held:
            return Action(symbol, "close", held_position.quantity, price, "avoid signal")
        return Action(symbol, "none", 0, None, "not held")

    # wait_for_pullback, wait_for_breakout_confirmation, short_term_trade_only,
    # long_term_investment_candidate: no action in v1.
    return Action(symbol, "none", 0, None, f"no action for assessment: {signal.assessment}")
