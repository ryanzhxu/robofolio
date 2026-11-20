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
    python3 research/backtest.py --lookback 5 --hold 10 --positions 5
    python3 research/backtest.py --grid
"""

import argparse
import statistics
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import bars  # noqa: E402

CORPUS = Path.home() / "Developer" / "finance-monorepo" / "backtesting" / "cache" / "free_price"

MIN_PRICE = 100.0      # the design's cost floor for quant
MIN_BARS = 1500
START = "2018-01-01"   # keeps the working set small; ~8 years of sessions

HALF_SPREAD = 0.005    # half a penny a share, each way
FIXED_PER_SHARE, FIXED_MIN = 0.005, 1.00
TIERED_PER_SHARE, TIERED_MIN = 0.0035, 0.35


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


def one_way_cost(price: float, shares: int, per_share: float, minimum: float) -> float:
    """Dollar cost of one side: commission plus half the spread."""
    if shares <= 0:
        return 0.0
    return max(minimum, per_share * shares) + HALF_SPREAD * shares


def run(data, days, lookback: int, hold: int, positions: int, allocation: float,
        per_share: float, minimum: float):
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

        ranked = []
        for symbol, series in data.items():
            a, b = series.get(past), series.get(entry_day)
            c = series.get(exit_day)
            # The price floor is a cost control, so it is applied to the
            # price on the day the decision is made -- never to the end of
            # the sample, which would be selecting on the outcome.
            if a and b and c and a > 0 and b >= MIN_PRICE:
                ranked.append((b / a - 1.0, symbol, b, c))
        if len(ranked) < positions * 4:
            index += hold
            continue

        ranked.sort()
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
        f"  {label:<8}{len(strat):>5} periods{net:>9.2f}%{mkt:>9.2f}%"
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
    args = parser.parse_args()

    print(f"loading corpus (>= {MIN_BARS} bars, from {START}; "
          f"${MIN_PRICE:.0f} floor applied per decision) ...")
    data = load()
    days = sessions(data)
    print(f"  {len(data)} symbols, {len(days)} sessions {days[0]} -> {days[-1]}")
    print(f"  allocation ${args.allocation:,.0f} across {args.positions} positions")
    print()
    print("  SURVIVORSHIP: the corpus holds currently-listed names only, so a")
    print("  loser-buying strategy is tested where losers survived. Upper bound.")
    print()
    header = (
        f"  {'sched':<8}{'periods':>12}{'net/yr':>9}{'universe':>9}"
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
        for label, per_share, minimum in (
            ("fixed", FIXED_PER_SHARE, FIXED_MIN),
            ("tiered", TIERED_PER_SHARE, TIERED_MIN),
        ):
            strat, bench, trades, costs = run(
                data, days, lookback, hold, positions, args.allocation, per_share, minimum
            )
            report(label, strat, bench, trades, costs, hold, args.allocation)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
