"""The quant book: sector-neutral short-horizon reversal, as an experiment.

Pure decision logic, like `decide.py` -- no network, no database, no
clock -- so the whole thing can be tested against plain values.

## Read this first: there is no measured edge here

`research/backtest.py` tested this family thoroughly and it does not
beat owning the universe. The split-sample test is the one that settles
it: select a configuration on 2018-2022 and measure it on 2023-2026,
sector-neutral, 20 positions, and **no cell is positive in both
halves**. The in-sample winner (lookback 3 / hold 10, +1.35%) returns
-4.17% out of sample; the out-of-sample winner (lookback 5 / hold 5,
+4.76%) was near-worst in sample at -7.05%. Twelve cells, zero
persistence.

So this book is not here because it is expected to make money. It is
here to be a second, independent decision process running on the same
execution path as the signal book, so the two can be compared on live
fills rather than on backtests.

**The configuration is chosen for consistency, not performance.**
Lookback 5 / hold 10 was the only cell approximately flat in both
halves (+0.38%, -0.97%) rather than swinging ten points. A consistent
zero is a better control arm than an inconsistent positive, because
when it diverges from the backtest the divergence is information about
execution rather than noise about alpha.

If this book makes money, the honest first hypothesis is luck. Anyone
reading a good month here should re-read the paragraph above.

## What it does each session

1. Rank the liquid universe by its `lookback`-session return, minus the
   median return of the name's own sector.
2. Buy the bottom `max_positions` that are not already held.
3. Exit on three conditions, all ahead of any entry: a stop, the
   holding period, and the book-level drawdown halt in
   `killswitch.py` which is shared with the signal book.

## The two filters, and why the price floor is not the important one

`min_share_price` is a tick-cost control inherited from the signal
book. `min_dollar_volume` is the one that matters, and it exists
because its absence invalidated four rounds of backtest results: a
$100 floor applied to *adjusted* closes admits former microcaps, since
a reverse split lifts their whole history above the threshold. One name
in the corpus passed a $100 floor while really trading at $6 on five
shares a day.

Live quotes are unadjusted so the floor behaves correctly here, but
dollar volume is still the filter that answers the question actually
being asked, which is whether a position of this size can be filled.

## The stop is a brake, not a signal

The backtest modelled no stop, so adding one makes the live book differ
from the thing that was measured. `quant_stop` is therefore set wide --
a disaster brake for an unattended book, not a parameter contributing
to the strategy. Narrowing it would be a strategy change and should be
backtested as one.
"""

import datetime
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from runner.bars import Bar
from runner.book import Book
from runner.config import Config
from runner.decide import Action, buy_limit, held_days, sell_limit, size_position

# A sector median over fewer peers than this is mostly the stock itself,
# so subtracting it would remove the signal rather than the sector.
MIN_SECTOR_PEERS = 8
# How many candidates to quote per free slot. See `decide_all`.
SHORTLIST_FACTOR = 3


@dataclass(frozen=True)
class Candidate:
    symbol: str
    score: Decimal       # lookback return minus the sector median
    raw_return: Decimal  # before the sector adjustment, for the log
    price: Decimal       # last close, for the log only; never used to price an order
    sector: str


def lookback_return(bars: Sequence[Bar], lookback: int) -> Decimal | None:
    """Return over the last `lookback` sessions, or None if unmeasurable.

    None rather than zero for a short or zero-priced history: a name with
    no measurable return must be excluded from the ranking, not ranked as
    though it had not moved, which would place it in the middle of the
    cross-section and make it eligible to be bought.
    """
    if lookback <= 0 or len(bars) < lookback + 1:
        return None
    start, end = bars[-(lookback + 1)].close, bars[-1].close
    if start <= 0:
        return None
    return end / start - Decimal(1)


def median_dollar_volume(bars: Sequence[Bar], window: int) -> Decimal | None:
    """Median close x volume over the last `window` sessions.

    The median rather than the mean, because one block print or one
    halt-and-reopen day should not qualify a name that is otherwise
    untradeable -- and the filter exists precisely to exclude names
    whose volume is lumpy.
    """
    if window <= 0 or not bars:
        return None
    recent = bars[-window:]
    if len(recent) < max(1, window // 2):
        return None
    return statistics.median(bar.close * bar.volume for bar in recent)


def rank(
    bars_by_symbol: Mapping[str, Sequence[Bar]],
    sector_of: Mapping[str, str],
    cfg: Config,
) -> list[Candidate]:
    """Eligible names, sector-neutralised, sorted worst-return-first.

    Sorted ascending because this is a reversal book: the bottom of the
    ranking is what gets bought. Ties break on symbol so the ordering is
    deterministic -- an unattended run that picks a different book from
    the same inputs cannot be reconciled against its own logs.
    """
    measured: list[tuple[Decimal, str, Decimal, str]] = []
    for symbol, bars in bars_by_symbol.items():
        sector = sector_of.get(symbol)
        # An unlabelled name is excluded rather than pooled: see the
        # module docstring in runner/sectors.py.
        if not sector:
            continue
        value = lookback_return(bars, cfg.quant_lookback)
        if value is None:
            continue
        price = bars[-1].close
        if price < cfg.min_share_price:
            continue
        liquidity = median_dollar_volume(bars, cfg.quant_liquidity_window)
        if liquidity is None or liquidity < cfg.quant_min_dollar_volume:
            continue
        measured.append((value, symbol, price, sector))

    by_sector: dict[str, list[Decimal]] = {}
    for value, _symbol, _price, sector in measured:
        by_sector.setdefault(sector, []).append(value)
    medians = {
        sector: statistics.median(values)
        for sector, values in by_sector.items()
        if len(values) >= MIN_SECTOR_PEERS
    }

    candidates = [
        Candidate(symbol, value - medians[sector], value, price, sector)
        for value, symbol, price, sector in measured
        if sector in medians
    ]
    candidates.sort(key=lambda c: (c.score, c.symbol))
    return candidates


def stop_price(entry_price: Decimal, stop: Decimal) -> Decimal:
    return entry_price * (Decimal(1) - stop)


def exits(bk: Book, prices: Mapping[str, Decimal], cfg: Config,
          today: datetime.date) -> list[Action]:
    """Close actions for held positions, evaluated before any entry.

    Order within a position matters the same way it does in
    `decide.decide`: the stop is checked before the holding period, so a
    name that gaps through its stop on the day it also matures is
    recorded as a stop rather than as a scheduled exit.

    A held symbol with no price produces no action at all. It cannot be
    sized or limit-priced, and guessing would either trap the position or
    submit an order at a made-up price.
    """
    actions: list[Action] = []
    for position in bk.positions:
        price = prices.get(position.symbol)
        if price is None or price <= 0:
            continue
        if cfg.quant_stop > 0:
            floor = stop_price(position.entry_price, cfg.quant_stop)
            if price <= floor:
                actions.append(Action(
                    position.symbol, "close", position.quantity,
                    sell_limit(price, cfg.limit_slippage),
                    f"stop: {price} at or below {floor}",
                ))
                continue
        age = held_days(position.opened_at, today)
        if age is not None and age >= cfg.quant_hold_days:
            actions.append(Action(
                position.symbol, "close", position.quantity,
                sell_limit(price, cfg.limit_slippage),
                f"held {age} days, at the {cfg.quant_hold_days}-day holding period",
            ))
    return actions


def entries(
    bk: Book,
    candidates: Sequence[Candidate],
    cfg: Config,
    prices: Mapping[str, Decimal],
    closing: Sequence[str] = (),
) -> list[Action]:
    """Open actions for the best-ranked names, up to the position cap.

    **`prices` must be live quotes, not the closes the ranking came
    from.** The two come from different feeds with different staleness:
    the ranking reads the chart feed, an order reads Finnhub, and only
    the quote is priced for execution. Sizing and limit-pricing off a
    bar would place orders against the chart feed's idea of the market
    -- the exact failure that kept the signal book from ever filling,
    where limits derived from a stale number "sit away from the market
    and simply not fill".

    A candidate with no live price is skipped rather than priced from
    its close. One missed name costs an opportunity; a book priced off
    stale data misreports every fill it gets.

    `closing` is the symbols this session is already exiting. They are
    excluded rather than counted as free slots: the exit may not fill,
    and buying into a name on the same day the book is selling it would
    cross the strategy with itself.

    The cap counts positions held *after* the planned exits, because a
    book at its cap that is exiting half of it should be able to refill.
    That is the behaviour the backtest measured -- it replaces the whole
    book every period -- so counting the cap any other way would make the
    live book a different strategy.

    **Spending is capped at `bk.uninvested` -- cash actually on hand.**
    `closing`'s proceeds are not credited: these are DAY limit orders
    that may not fill, and the signal book's `run._decide_all` already
    established the rule this mirrors -- a close decided today does not
    fund a buy today. Without this, a day that closes most of the book
    for its holding-period exit (every position opened together matures
    together) sizes every reopen at the full `per_position_usd` against
    a cash balance that is still mostly tied up in the names being sold,
    which is exactly what happened 2026-12-14: 19 opens sized to ~93,000
    against ~1,900 actually uninvested, caught only after submission by
    the end-of-run solvency check, too late to stop the orders.
    """
    exiting = set(closing)
    held = {p.symbol for p in bk.positions}
    remaining = len([p for p in bk.positions if p.symbol not in exiting])
    slots = cfg.max_positions - remaining
    if slots <= 0:
        return []

    available = bk.uninvested
    actions: list[Action] = []
    for candidate in candidates:
        if len(actions) >= slots:
            break
        if candidate.symbol in held or candidate.symbol in exiting:
            continue
        live = prices.get(candidate.symbol)
        if live is None or live <= 0:
            continue
        if live < cfg.min_share_price:
            # Re-checked against the live quote: the ranking's floor used
            # the close, and a name can gap below the cost floor between
            # the two.
            continue
        limit = buy_limit(live, cfg.limit_slippage)
        quantity = size_position(cfg.per_position_usd, limit)
        if quantity == 0:
            continue
        cost = limit * quantity
        if cost > available:
            continue
        available -= cost
        actions.append(Action(
            candidate.symbol, "open", quantity, limit,
            f"sector-neutral reversal: {candidate.raw_return:.4f} vs "
            f"{candidate.sector}, score {candidate.score:.4f}",
        ))
    return actions


def quote_targets(
    bk: Book, candidates: Sequence[Candidate], cfg: Config
) -> list[str]:
    """Every symbol the session must quote: held names, then the shortlist.

    Deduplicated and ordered, because the two sets overlap -- a held name
    that is still falling is in both -- and the caller counts this to log
    how many quotes were *attempted*.

    That count is the point of having this as its own function.
    `len(prices)` counts only the quotes that came back, so `quoted 73`
    reads identically whether 73 or 80 were asked for, and a
    rate-limited session shows up as a book that quietly opened fewer
    positions than it chose rather than as an error. The denominator has
    to come from here rather than being recomputed at the call site, or
    the shortlist rule is written down in two places and they drift.
    """
    shortlist = [c.symbol for c in candidates[:cfg.max_positions * SHORTLIST_FACTOR]]
    return list(dict.fromkeys([p.symbol for p in bk.positions] + shortlist))


def decide_all(
    bk: Book,
    bars_by_symbol: Mapping[str, Sequence[Bar]],
    sector_of: Mapping[str, str],
    cfg: Config,
    today: datetime.date,
    quote: Callable[[str], Decimal | None],
) -> tuple[list[Action], list[Candidate], dict[str, Decimal]]:
    """The session's actions, the ranking behind them, and the prices used.

    `bars_by_symbol` carries the signal and `quote` carries the market.
    Only the ranking comes from the bars; every order is priced from a
    live quote.

    **The bars are not purely settled history.** During a session the
    chart feed serves a populated, still-moving bar for the current day,
    and `bars.parse_chart` keeps it, so the last point of the lookback
    window is the price *now*. Measured 2026-11-25: AMD ranked at
    -0.2933, which is its 10:22 quote over the 18 Nov close, not the
    -0.2341 the settled close gives.

    That is deliberate and it is what the backtest measured. With
    `skip=0`, `research/backtest.py` ranks on `close(entry_day)` and
    fills at that same close, so signal endpoint and entry price are one
    number; live, both are the 10:20 quote. Truncating to settled bars
    would rank on the previous close and buy a session later, which is a
    convention nobody has measured.

    The live-only hazard this leaves is worth naming, because the
    backtest could not have found it: `close(t)` is a settled
    consolidated close, while the quote is one venue's last trade. It
    both selects a name and prices its order, so a bad tick is
    self-confirming. The 15% stop is the only thing between that and a
    fill.

    ## Why `quote` is a callable and not a mapping

    The ranking has to exist before anyone knows which names matter, and
    the universe is ~435 symbols against a book of 20. Quoting all of
    them would be ~435 live calls a session to price at most 20 orders.
    So this ranks first, then quotes only the held positions and the
    shortlist it could plausibly buy into.

    The shortlist is deliberately longer than the number of free slots:
    candidates get dropped for having no quote, for gapping below the
    cost floor, and for already being held, and a shortlist of exactly
    N would under-fill the book every time any of those happened.

    Returns the prices as well as the actions because the caller needs
    them to mark the book to market for the kill switch, and re-quoting
    for that would be both wasteful and inconsistent -- two different
    prices for one session is a reconciliation problem nobody can win.
    """
    candidates = rank(bars_by_symbol, sector_of, cfg)

    prices: dict[str, Decimal] = {}
    for symbol in quote_targets(bk, candidates, cfg):
        price = quote(symbol)
        if price is not None and price > 0:
            prices[symbol] = price

    closes = exits(bk, prices, cfg, today)
    opens = entries(bk, candidates, cfg, prices, [a.symbol for a in closes])
    return closes + opens, candidates, prices
