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

import datetime
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from runner.book import Book, Position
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


def buy_limit(price: Decimal, slippage: Decimal) -> Decimal:
    """A buy limit placed `slippage` *through* the quote, so it can fill.

    A limit priced at the quote is not a price anyone is offering: a buy
    fills against the ask, and the quote this is derived from is Finnhub's
    last trade at a different venue. The design predicted the consequence
    exactly -- limits derived from a stale number "sit away from the market
    and simply not fill" -- and every run so far did that.

    This does not mean overpaying. A buy limit above the ask executes *at
    the ask*; the limit is a worst-case cap, not the price paid. What it
    buys is the right to be filled at all.

    The offset stays small on purpose. IBKR rejects an order whose limit is
    "more than the allowed amount away from the reference price" -- its own
    words, returned by /orders/whatif -- so pricing far through the market
    does not guarantee a fill, it risks rejection. Crossing a typical
    large-cap spread needs basis points: AAPL's was measured at 2 cents,
    about 0.56 bps.
    """
    return price * (Decimal(1) + slippage)


def sell_limit(price: Decimal, slippage: Decimal) -> Decimal:
    """A sell limit placed `slippage` through the quote, for the same reason.

    An exit that does not fill is worse than an entry that does not: the
    position stays on, and `avoid` and a breached invalidation level are
    both the strategy saying it wants out now.
    """
    return price * (Decimal(1) - slippage)


def take_profit_price(entry_price: Decimal, take_profit: Decimal) -> Decimal:
    """The price at which a position has done what it was opened to do."""
    return entry_price * (Decimal(1) + take_profit)


def held_days(opened_at: str, today: datetime.date) -> int | None:
    """Calendar days a position has been open, or None if unparseable.

    None rather than 0: an unreadable `opened_at` must not read as "opened
    today" and silently reset the clock on every run, which would make the
    maximum-hold exit unreachable -- the exact failure this exit exists to
    prevent.
    """
    try:
        opened = datetime.date.fromisoformat(opened_at[:10])
    except (ValueError, TypeError):
        return None
    return (today - opened).days


def position_exits(
    position: Position,
    cfg: Config,
    price: Decimal,
    today: datetime.date | None = None,
) -> Action | None:
    """The three exits that need no entry signal, or None to carry on.

    Until these existed the only ways out were a breached invalidation
    level sitting 13-27% below entry and an `avoid` assessment that has
    never once been returned in any observed run -- so a position was, in
    practice, permanent. A strategy that buys a dip expecting reversion
    and then does nothing when reversion arrives is not the strategy it
    claims to be.

    The stop is checked first: when a name gaps through both bands in one
    session, getting out matters more than the reason recorded for it.

    ## Why this is separate from `decide`

    Every input here is either stored on the position at entry --
    `invalidation_level`, `entry_price`, `opened_at` -- or a live price
    from Finnhub. **None of them reads the signals service.** That is
    what lets a session still exit when a held name's entry signal is
    unreachable, instead of stopping the whole run and leaving every
    other position unexamined.

    It cost a real exit to learn that: the signals service aborted 3 of
    12 sessions on one unresponsive held symbol (CDNS 18 Nov, IBM 25
    Nov, MSFT 30 Nov 2026), and `run.py`'s own argument for skipping a
    flaky *candidate* -- aborting costs every opportunity plus the
    mark-to-market the kill switch runs on -- applies with more force to
    a held one.

    What genuinely needs the service is the `avoid` exit, which is in
    `decide` rather than here because it is an assessment, not a
    property of the position.
    """
    if position.invalidation_level is not None and price <= position.invalidation_level:
        return Action(
            position.symbol,
            "close",
            position.quantity,
            sell_limit(price, cfg.limit_slippage),
            "invalidation level breached",
        )

    if cfg.take_profit > 0:
        target = take_profit_price(position.entry_price, cfg.take_profit)
        if price >= target:
            return Action(
                position.symbol,
                "close",
                position.quantity,
                sell_limit(price, cfg.limit_slippage),
                f"take profit: {price} reached target {target}",
            )

    if cfg.max_hold_days > 0 and today is not None:
        age = held_days(position.opened_at, today)
        if age is not None and age >= cfg.max_hold_days:
            return Action(
                position.symbol,
                "close",
                position.quantity,
                sell_limit(price, cfg.limit_slippage),
                f"held {age} days, at the {cfg.max_hold_days}-day maximum",
            )

    return None


def decide(
    signal: EntrySignal,
    bk: Book,
    cfg: Config,
    price: Decimal | None,
    today: datetime.date | None = None,
) -> Action:
    symbol = signal.symbol

    if signal.assessment not in KNOWN_ASSESSMENTS:
        return Action(symbol, "none", 0, None, f"unrecognised assessment: {signal.assessment!r}")

    if price is None:
        return Action(symbol, "none", 0, None, "no current price available")

    held_position = next((p for p in bk.positions if p.symbol == symbol), None)
    held = held_position is not None

    # The three exits, all ahead of the assessment table. See
    # `position_exits` for why they are their own function.
    if held:
        exit_action = position_exits(held_position, cfg, price, today)
        if exit_action is not None:
            return exit_action

    if signal.assessment == "buy_now":
        if held:
            return Action(symbol, "none", 0, None, "already held")
        if len(bk.positions) >= cfg.max_positions:
            return Action(symbol, "none", 0, None, "at position cap")
        if price < cfg.min_share_price:
            # A cost control, not a view on the company. At ~$2,000 a
            # position the commission floor is already ~5bp a side; on a
            # low-priced name the penny tick adds several more, and the
            # round trip can exceed any edge this strategy claims. Exits
            # are deliberately exempt -- never trap a position because it
            # got cheaper.
            return Action(
                symbol, "none", 0, None,
                f"share price {price} below the {cfg.min_share_price} cost floor",
            )
        limit = buy_limit(price, cfg.limit_slippage)
        # Sized against the limit, not the quote, so the per-position
        # budget still holds when the fill comes in at the worst allowed
        # price rather than the best.
        quantity = size_position(cfg.per_position_usd, limit)
        if quantity == 0:
            return Action(symbol, "none", 0, None, "price exceeds per-position allocation")
        return Action(symbol, "open", quantity, limit, signal.reason)

    if signal.assessment == "avoid":
        if held:
            return Action(
                symbol,
                "close",
                held_position.quantity,
                sell_limit(price, cfg.limit_slippage),
                "avoid signal",
            )
        return Action(symbol, "none", 0, None, "not held")

    # wait_for_pullback, wait_for_breakout_confirmation, short_term_trade_only,
    # long_term_investment_candidate: no action in v1.
    return Action(symbol, "none", 0, None, f"no action for assessment: {signal.assessment}")
