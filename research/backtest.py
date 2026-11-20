"""Backtest the quant strategy against the corpus, with real costs.

Stdlib only, so this runs anywhere the corpus does and needs no research
machine to be standing yet.

## What is being tested

Cross-sectional short-horizon reversal, long-only: at each rebalance,
rank the universe by its return over the lookback window and buy the
worst performers, equally weighted, for a fixed holding period.

That is the simplest rule that fits the design's constraints -- purely
technical, relative value (it buys what fell *relative to the
cross-section*, not what fell absolutely), days-to-weeks horizon, and
long-only, which `runner/book.py` requires because it refuses a negative
position.

Starting simple is deliberate. A PCA residual or a cointegrated pair may
well be better, but if the plainest version of the effect does not clear
costs then a more elaborate version needs to explain why it would, and
the plainest version is the one whose result cannot be a fitting
artefact.

## Three rankings, because "fell the most" is three different questions

`--signal raw` ranks on the plain lookback return. The plain version
loses to its own universe, and the reason to suspect *why* came from the
live signal book: on a market-wide selloff day it produced 60 qualifying
candidates at once, which is not 60 opportunities, it is one -- the
market fell and everything fell with it. A ranking on raw return buys
beta and calls it weakness.

So two controls, each removing a different part of "everything fell":

`--signal sector` subtracts the median lookback return of the name's own
sector, from real SEC SIC codes (`research/sectors.py`). It buys the
name that fell relative to its peers, so an entire sector selling off
produces no signal at all.

`--signal beta` subtracts `beta_i` times the universe's lookback return,
with beta estimated from trailing daily returns. It buys the name that
fell by more than its own sensitivity to the market explains.

These are not the same control and neither subsumes the other: a stock
can fall in line with its sector while the sector falls much more than
its beta implies. `--signal all` runs the three side by side, which is
the only way the comparison means anything -- same periods, same floor,
same costs.

## What the three rankings measured (2026-11-19), so nobody re-runs this

Lookback 5, hold 10, 5 positions, alpha against the same universe:

    raw      -4.97%      sector    -14.01%      beta    -11.85%

**Both controls made it worse, and they agree.** That is not a null
result, it inverts the hypothesis. If removing the sector move and
removing the beta move each roughly triple the loss, then the
idiosyncratic part of a 5-day decline *continues* rather than reverting,
and the raw version only looked less bad because it was partly long a
market factor that did revert. Two independent controls reaching the
same conclusion is the reason to believe it.

The obvious next question is the sign flip, so it was tested rather than
argued about: `--reverse`, buying the top of the ranking, returns
**-64%** alpha on all three rankings. So both tails of the 5-day
cross-section underperform -- extreme movers of either sign are a
high-volatility cohort that bleeds, and the exploitable asymmetry (the
winners fall much harder than the losers) lives on the **short** side,
which `runner/book.py` forbids by refusing a negative position.

`--grid --signal sector` repeats the shape the raw grid showed: 10 of 12
cells deeply negative, and the only positive region at lookback 3
(+22.68% at hold 5, +13.17% at hold 10) carrying Sharpe 0.15 and 0.09 on
a 42% and 39% win rate. The breadth test is what settles it:

    positions      5       10       20       40       80
    alpha     +22.68%  +15.00%   +2.03%   +4.85%   +2.38%
    sharpe       0.15     0.19     0.06     0.20     0.04
    cost/yr     0.55%    0.93%    1.70%    3.27%    6.57%

A real per-name expectancy would hold alpha roughly flat while breadth
raised Sharpe. Instead alpha falls ~10x and Sharpe never clears 0.20:
the return lived in a few extreme observations, which five positions
can catch and eighty cannot.

And the cost column is the sting in it. Breadth is the only cure for a
lottery distribution, and breadth is exactly what a $100k book cannot
buy: at 80 positions each is $1,250, so the **$1.00 minimum commission
is 0.08% a side**, and the schedule that was irrelevant at 5 positions
(0.55%/yr) costs 6.57%/yr against 2.38% of alpha. Costs are not what
kills this strategy -- but they are what forbids the fix.

## Costs are modelled, not assumed away

Measured from this account, not from a textbook:

  commission  IBKR Pro Fixed  $0.005/share, $1.00 minimum per order
              IBKR Pro Tiered $0.0035/share, $0.35 minimum per order
  spread      half a cent per share each way, because the tick is a
              penny and the design's universe is priced high enough that
              the quote sits on it

Both schedules are reported, because the account is on Fixed today and
switching to Tiered is pending. A strategy that only works on one of
them is a strategy that depends on a billing setting.

## The beta control the design demands

A long-only book that buys losers is partly just long the market, so a
gross return means nothing on its own. Every result is reported against
the equal-weighted return of the same universe over the same periods. The
number that matters is the difference.

## Survivorship bias, stated because it inflates every figure here

The corpus is a snapshot of *currently listed* names. Companies that
failed are absent, so any strategy that buys losers is being tested on a
sample where the losers survived by construction. This overstates
returns, and it overstates them most for exactly this strategy. Treat
every figure below as an upper bound.

Usage:
    python3 research/backtest.py
    python3 research/backtest.py --signal all
    python3 research/backtest.py --signal sector --lookback 5 --hold 10
    python3 research/backtest.py --grid --signal sector
"""

import argparse
import statistics
import sys
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research import sectors  # noqa: E402
from runner import bars  # noqa: E402

CORPUS = Path.home() / "Developer" / "finance-monorepo" / "backtesting" / "cache" / "free_price"

MIN_PRICE = 100.0      # the design's cost floor for quant
MIN_BARS = 1500
START = "2018-01-01"   # keeps the working set small; ~8 years of sessions

HALF_SPREAD = 0.005    # half a penny a share, each way
FIXED_PER_SHARE, FIXED_MIN = 0.005, 1.00
TIERED_PER_SHARE, TIERED_MIN = 0.0035, 0.35

SIGNALS = ("raw", "sector", "beta")
# A sector median over fewer than this many peers is mostly the stock
# itself, so subtracting it would remove the signal rather than the
# sector. Names in thinner groups are dropped from the ranking that day.
MIN_SECTOR_PEERS = 8
BETA_WINDOW = 120      # trailing sessions used to estimate beta
BETA_MIN_OBS = 40      # below this the beta is noise, so the name is skipped
NAN = float("nan")


def load(start: str = START) -> dict[str, dict[str, float]]:
    """{symbol: {date: adjusted close}}, with NO price filter applied here.

    The price floor is applied at each decision date instead, in `run`.
    Filtering on the *last* bar -- which the first version of this did --
    selects names that had risen by the end of the sample and hands the
    backtest a universe of winners chosen with hindsight. It produced
    84%/yr for the strategy and 32%/yr for the universe, and the second
    number is what gave it away: an equal-weighted universe does not
    compound at 32% a year, so the universe was the artefact.
    """
    out: dict[str, dict[str, float]] = {}
    for path in sorted(CORPUS.glob("*.csv")):
        rows = bars.read_cache(path)
        if len(rows) < MIN_BARS:
            continue
        series = {r.date: float(r.close) for r in rows if r.date >= start}
        if len(series) > 250:
            out[path.stem] = series
    return out


def sessions(data: dict[str, dict[str, float]], coverage: float = 0.9) -> list[str]:
    """Dates where most of the universe trades, so ranks are comparable."""
    counts: dict[str, int] = {}
    for series in data.values():
        for day in series:
            counts[day] = counts.get(day, 0) + 1
    needed = len(data) * coverage
    return sorted(day for day, n in counts.items() if n >= needed)


def daily_returns(data, days) -> tuple[dict[str, array], array]:
    """Per-symbol daily returns aligned to `days`, plus the universe's.

    Aligned into `array("d")` with NaN for gaps rather than left as dicts
    because the beta estimate reads a 120-session window per symbol per
    rebalance -- 80 million reads over a full run. A dict lookup per read
    makes that minutes; an indexable array of machine doubles makes it
    seconds, and 3,200 symbols of history costs ~50 MB this way against
    several hundred as Python floats.

    Only built for `--signal beta`; the other two rankings never ask.
    """
    width = len(days)
    returns: dict[str, array] = {}
    total = [0.0] * width
    count = [0] * width
    for symbol, series in data.items():
        closes = array("d", [series.get(day, NAN) for day in days])
        row = array("d", [NAN]) * width
        for i in range(1, width):
            previous, current = closes[i - 1], closes[i]
            # NaN is the only value not equal to itself, which is the
            # cheapest available gap test.
            if previous == previous and current == current and previous > 0:
                value = current / previous - 1.0
                row[i] = value
                total[i] += value
                count[i] += 1
        returns[symbol] = row
    universe = array("d", [total[i] / count[i] if count[i] else NAN for i in range(width)])
    return returns, universe


def trailing_beta(row: array, universe: array, index: int) -> float | None:
    """Beta of one symbol against the equal-weighted universe, or None.

    Single-pass sums rather than building the paired lists: this is the
    hot loop of the whole script.
    """
    start = max(1, index - BETA_WINDOW)
    n = 0
    sum_r = sum_u = sum_uu = sum_ru = 0.0
    for i in range(start, index):
        r, u = row[i], universe[i]
        if r != r or u != u:
            continue
        n += 1
        sum_r += r
        sum_u += u
        sum_uu += u * u
        sum_ru += r * u
    if n < BETA_MIN_OBS:
        return None
    variance = sum_uu - sum_u * sum_u / n
    if variance <= 0:
        return None
    return (sum_ru - sum_r * sum_u / n) / variance


def rank(rows, signal, sector_of, returns, universe, index):
    """Re-score `(raw_return, symbol, entry, exit)` rows for one ranking.

    Returns rows with element 0 replaced by the score to sort ascending
    on. Elements 2 and 3 are untouched, so the universe benchmark is
    computed over whatever set survived -- which is the point: alpha is
    only meaningful against the opportunity set the signal actually saw.
    """
    if signal == "raw" or not rows:
        return rows

    if signal == "sector":
        grouped: dict[str, list[float]] = {}
        for raw, symbol, _entry, _exit in rows:
            grouped.setdefault(sector_of.get(symbol, "unknown"), []).append(raw)
        medians = {
            group: statistics.median(values)
            for group, values in grouped.items()
            if len(values) >= MIN_SECTOR_PEERS
        }
        scored = []
        for raw, symbol, entry, exit_price in rows:
            group = sector_of.get(symbol, "unknown")
            if group in medians:
                scored.append((raw - medians[group], symbol, entry, exit_price))
        return scored

    # beta: the universe's own lookback return, scaled by each name's
    # sensitivity to it. Taken as the mean of the same rows so that the
    # market being subtracted is the market the signal could see.
    market = statistics.fmean(raw for raw, _s, _e, _x in rows)
    scored = []
    for raw, symbol, entry, exit_price in rows:
        row = returns.get(symbol)
        beta = trailing_beta(row, universe, index) if row is not None else None
        if beta is not None:
            scored.append((raw - beta * market, symbol, entry, exit_price))
    return scored


def one_way_cost(price: float, shares: int, per_share: float, minimum: float) -> float:
    """Dollar cost of one side: commission plus half the spread."""
    if shares <= 0:
        return 0.0
    return max(minimum, per_share * shares) + HALF_SPREAD * shares


def run(data, days, lookback: int, hold: int, positions: int, allocation: float,
        per_share: float, minimum: float, signal: str = "raw",
        sector_of: dict[str, str] | None = None,
        returns: dict[str, array] | None = None, universe: array | None = None,
        reverse: bool = False):
    """Walk forward over non-overlapping holding periods.

    Non-overlapping deliberately: it makes every period an independent
    observation and removes any question about how overlapping books
    would have been financed.
    """
    strategy, benchmark, trades, costs_paid = [], [], 0, 0.0
    index = lookback
    while index + hold < len(days):
        formed, entry_day, exit_day = days[index], days[index], days[index + hold]
        past = days[index - lookback]

        rows = []
        for symbol, series in data.items():
            a, b = series.get(past), series.get(entry_day)
            c = series.get(exit_day)
            # The price floor is a cost control, so it is applied to the
            # price on the day the decision is made -- never to the end of
            # the sample, which would be selecting on the outcome.
            if a and b and c and a > 0 and b >= MIN_PRICE:
                rows.append((b / a - 1.0, symbol, b, c))
        ranked = rank(rows, signal, sector_of or {}, returns or {}, universe, index)
        if len(ranked) < positions * 4:
            index += hold
            continue

        ranked.sort(reverse=reverse)
        picked = ranked[:positions]
        per_position = allocation / positions

        gross, net = 0.0, 0.0
        for _signal, _symbol, entry, exit_price in picked:
            shares = int(per_position // entry)
            if shares <= 0:
                continue
            cost = one_way_cost(entry, shares, per_share, minimum) + one_way_cost(
                exit_price, shares, per_share, minimum
            )
            gross += (exit_price - entry) * shares
            net += (exit_price - entry) * shares - cost
            costs_paid += cost
            trades += 2
        strategy.append(net / allocation)
        benchmark.append(
            statistics.fmean((c / b - 1.0) for _s, _sym, b, c in ranked)
        )
        index += hold
    return strategy, benchmark, trades, costs_paid


def annualise(period_returns: list[float], hold: int) -> float:
    if not period_returns:
        return 0.0
    periods_per_year = 252 / hold
    mean = statistics.fmean(period_returns)
    return ((1 + mean) ** periods_per_year - 1) * 100


def report(label, strat, bench, trades, costs, hold, allocation):
    if not strat:
        print(f"  {label}: no periods")
        return
    net = annualise(strat, hold)
    mkt = annualise(bench, hold)
    wins = sum(1 for r in strat if r > 0) / len(strat) * 100
    sd = statistics.pstdev(strat) if len(strat) > 1 else 0.0
    sharpe = (statistics.fmean(strat) / sd * (252 / hold) ** 0.5) if sd else 0.0
    # One-sided turnover as a fraction of the book per month. The whole
    # book is replaced each period, so it is one book-turn per period,
    # not one per position -- the first version multiplied by the position
    # count and reported 1050% where the truth is near 210%.
    turnover = (252 / hold) / 12 * 100
    print(
        f"  {label:<16}{len(strat):>9}{net:>9.2f}%{mkt:>9.2f}%"
        f"{net - mkt:>+9.2f}%{wins:>8.0f}%{sharpe:>7.2f}"
        f"{costs / allocation * 100 / (len(strat) * hold / 252):>8.2f}%"
        f"{turnover:>9.0f}%"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lookback", type=int, default=5)
    parser.add_argument("--hold", type=int, default=10)
    parser.add_argument("--positions", type=int, default=5)
    parser.add_argument("--allocation", type=float, default=100_000.0)
    parser.add_argument("--grid", action="store_true")
    parser.add_argument("--breadth", action="store_true",
                        help="hold the signal fixed and vary the position count")
    parser.add_argument("--signal", default="raw", choices=(*SIGNALS, "all"),
                        help="how to rank: raw return, sector-relative, or beta-residual")
    parser.add_argument("--reverse", action="store_true",
                        help="buy the top of the ranking instead of the bottom "
                             "(momentum rather than reversal)")
    args = parser.parse_args()

    wanted = list(SIGNALS) if args.signal == "all" else [args.signal]

    print(f"loading corpus (>= {MIN_BARS} bars, from {START}; "
          f"${MIN_PRICE:.0f} floor applied per decision) ...")
    data = load()
    days = sessions(data)
    print(f"  {len(data)} symbols, {len(days)} sessions {days[0]} -> {days[-1]}")
    print(f"  allocation ${args.allocation:,.0f} across {args.positions} positions")

    sector_of: dict[str, str] = {}
    if "sector" in wanted:
        labels = sectors.load()
        if not labels:
            print("  no sector cache; run `python3 research/sectors.py` first", file=sys.stderr)
            return 1
        sector_of = {s: g for s, g in labels.items() if s in data}
        covered = len(sector_of) / len(data) * 100
        print(f"  sectors: {len(sector_of)} of {len(data)} symbols labelled "
              f"({covered:.0f}%), {len(set(sector_of.values()))} groups")

    returns: dict[str, array] = {}
    market: array | None = None
    if "beta" in wanted:
        print(f"  aligning daily returns for {BETA_WINDOW}d betas ...", flush=True)
        returns, market = daily_returns(data, days)

    print()
    print("  SURVIVORSHIP: the corpus holds currently-listed names only, so a")
    print("  loser-buying strategy is tested where losers survived. Upper bound.")
    print()
    header = (
        f"  {'signal':<8}{'sched':<8}{'periods':>9}{'net/yr':>9}{'universe':>9}"
        f"{'alpha':>9}{'win':>8}{'sharpe':>7}{'cost/yr':>8}{'turn/mo':>9}"
    )

    if args.breadth:
        # A 39% win rate with a positive mean is a lottery distribution at
        # 5 positions. If the expectancy is real, breadth should convert it
        # into something with a Sharpe; if Sharpe stays flat as positions
        # rise, there was no expectancy to converge on.
        combos = [(args.lookback, args.hold, n) for n in (5, 10, 20, 40, 80)]
    elif args.grid:
        combos = [(lb, h, args.positions) for lb in (3, 5, 10, 20) for h in (5, 10, 20)]
    else:
        combos = [(args.lookback, args.hold, args.positions)]
    for lookback, hold, positions in combos:
        print(f"lookback {lookback}d, hold {hold}d, {positions} positions")
        print(header)
        for signal in wanted:
            for label, per_share, minimum in (
                ("fixed", FIXED_PER_SHARE, FIXED_MIN),
                ("tiered", TIERED_PER_SHARE, TIERED_MIN),
            ):
                strat, bench, trades, costs = run(
                    data, days, lookback, hold, positions, args.allocation,
                    per_share, minimum, signal, sector_of, returns, market,
                    args.reverse,
                )
                report(f"{signal:<8}{label}", strat, bench, trades, costs,
                       hold, args.allocation)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
