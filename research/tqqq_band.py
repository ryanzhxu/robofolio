"""Independently verify BestFolio's "TQQQ/QQQ 200MA Band (+4%/-3%)" strategy.

A friend shared this with Ryan: hold TQQQ (3x Nasdaq-100) while SPY closes
more than 4% above its 200-day SMA, rotate to QQQ (1x, never cash) when SPY
closes more than 3% below it, hold the current position in between. The
asymmetric band and the unleveraged (not cash) defensive leg both trace to
real research -- Gayed & Bilello's 200-day trend filter and the leveraged-ETF
volatility-decay literature -- so the question here is not "is the mechanism
real" but **"is 4% / -3% / 200 days a robust choice, or a knife's-edge fit to
one backtest?"** That is a checkable question with this corpus's own tools:
real costs, a parameter sweep, and a split by era.

## Why this uses real TQQQ prices, not BestFolio's 1985-2026 backtest

TQQQ launched 2010-02-11. Everything before that is a *synthetic* 3x
construction, and BestFolio's own -95.5% max-drawdown headline comes from
the Oct 2002 dot-com unwind -- a period eight years before the fund existed.
That is a reasonable stress test for the trend-filter *mechanism*, but it is
not evidence about this specific fund's tradable history. This script
therefore restricts to 2010-02-11 onward, where TQQQ, QQQ and SPY all
actually traded, and still contains two real stress tests of its own: the
2020-03 COVID crash and the 2022 rate-hike bear market.

## Data

Fetched (not synthesized) via the same `yfinance auto_adjust=True` path the
monorepo's research corpus uses (`backtesting.free_price_cache`), cached
there so this never re-fetches. SPY's history (from 1993) is used only to
seed the 200-day SMA before TQQQ existed -- SPY and QQQ are never traded in
this script, only used as the regime signal and the defensive leg.

## Costs

Reuses this file's sibling `research/backtest.py`'s cost model
(`one_way_cost`, `FIXED_PER_SHARE`/`FIXED_MIN` -- IBKR Pro Fixed) rather than
inventing a second one. A rotation is two trades: sell the whole position in
the old instrument, buy the new one with the proceeds.

## What it measured (2026-12-20)

4,240 sessions, 2010-02-11 to 2026-12-18, costs included.

    strategy                      cagr   sharpe    maxdd   switches
    band 200d +4%/-3%            34.2%     0.85   -59.9%         18
    buy and hold TQQQ            39.7%     0.85   -81.7%          -
    buy and hold QQQ             18.7%     0.93   -35.1%          -

**The band is robust and it is not alpha.** Both halves of that matter.

*Robust*, which was the question this file was written to answer. Across
the full 5x5x5 grid -- 125 combinations of window, buy band and sell band
-- Sharpe runs from **0.71 to 0.90, median 0.81, stdev 0.04**. The
published 200/+4%/-3% ranks **15th of 125**. A knife's-edge fit looks like
one cell towering over its neighbours and the published choice sitting on
top of it; this looks like a plateau with the published choice comfortably
inside it but not cherry-picked. That is the signature of a mechanism
rather than a fitted number, and it is the opposite of what
`research/backtest.py` found for short-horizon reversal, whose one
positive cell *moved* when a data defect was fixed.

*Not alpha.* **Buy-and-hold QQQ's 0.93 Sharpe beats all 125 band
combinations**, and buy-and-hold TQQQ matches the published combo exactly
at 0.85. What the band actually buys is drawdown: -59.9% against TQQQ's
-81.7%, paid for with 5.5 points of CAGR. That is the same shape as this
project's finding about the 15% stop -- a risk-reduction device that
improves anything it is applied to, not an edge. Keep it for the drawdown,
never for the return.

Sub-period detail, which is where a trend filter earns its reputation:

    through COVID crash (to 2020-03-01)   cagr 38.9%  sharpe 0.98  maxdd -41.4%
    through 2022 bear market start        cagr 47.4%  sharpe 1.07  maxdd -54.7%
    through 2022 bear market end          cagr 34.3%  sharpe 0.87  maxdd -59.5%

Note the direction: the filter looks best *before* the bear market it is
supposed to protect against, and its Sharpe falls as 2022 completes. The
18 switches over 16.8 years also mean the whole result rests on roughly
eighteen decisions, which is a very small sample however many sessions sit
between them.

**This needs pandas and does not run on the stdlib-only path.** It reads
the monorepo's `backtesting.free_price_cache`, so it runs against that
project's virtualenv, never on a trading box. Nothing in `runner/` imports
it.

Usage:
    python3 research/tqqq_band.py --window 200 --buy-band 0.04 --sell-band 0.03 --detail
    python3 research/tqqq_band.py --grid
"""

import argparse
import statistics
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from research.backtest import FIXED_MIN, FIXED_PER_SHARE, one_way_cost  # noqa: E402

sys.path.insert(0, str(Path.home() / "Developer" / "finance-monorepo"))
from backtesting.free_price_cache import (  # noqa: E402
    DEFAULT_FREE_PRICE_CACHE_DIR,
    load_or_fetch_free_adjusted_ohlcv,
)

ALLOCATION = 100_000.0
TQQQ_INCEPTION = "2010-02-11"


def load_closes(symbol: str, start: date, end: date) -> dict[str, float]:
    df = load_or_fetch_free_adjusted_ohlcv(
        symbol, start, end, cache_dir=DEFAULT_FREE_PRICE_CACHE_DIR
    )
    return {idx.date().isoformat(): float(c) for idx, c in zip(df.index, df["close"])}


def trailing_sma(closes: dict[str, float], window: int) -> dict[str, float]:
    """SMA keyed by date, using only `window` prior closes (no lookahead)."""
    days = sorted(closes)
    vals = [closes[d] for d in days]
    out: dict[str, float] = {}
    s = 0.0
    for i, d in enumerate(days):
        s += vals[i]
        if i >= window:
            s -= vals[i - window]
        if i >= window - 1:
            out[d] = s / window
    return out


def simulate(days: list[str], spy_sma: dict[str, float], spy: dict[str, float],
             qqq: dict[str, float], tqqq: dict[str, float],
             buy_band: float, sell_band: float) -> dict:
    """Walk forward one day at a time; the decision on day d uses d's own
    close (the live rule checks "right before market close", so this is not
    lookahead -- the position switches *into* the close it just measured,
    which is the best any daily-bar backtest can do for a same-day decision).
    """
    price = {"QQQ": qqq, "TQQQ": tqqq}
    position = "QQQ"   # conservative: unlevered until a clear buy signal
    shares = 0
    cash = ALLOCATION
    curve: list[tuple[str, float]] = []
    switches = 0
    for d in days:
        dev = spy[d] / spy_sma[d] - 1.0
        target = "TQQQ" if dev > buy_band else "QQQ" if dev < -sell_band else position
        if target != position:
            if shares > 0:
                px = price[position][d]
                cash += shares * px - one_way_cost(px, shares, FIXED_PER_SHARE, FIXED_MIN)
            position = target
            px = price[position][d]
            shares = int(cash // px)
            cash -= shares * px + one_way_cost(px, shares, FIXED_PER_SHARE, FIXED_MIN)
            switches += 1
        equity = cash + shares * price[position][d]
        curve.append((d, equity))
    return {"curve": curve, "switches": switches}


def metrics(curve: list[tuple[str, float]]) -> dict:
    values = [v for _d, v in curve]
    rets = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
    years = len(values) / 252.0
    cagr = (values[-1] / values[0]) ** (1 / years) - 1 if years > 0 else 0.0
    sd = statistics.pstdev(rets) if len(rets) > 1 else 0.0
    sharpe = statistics.fmean(rets) / sd * (252 ** 0.5) if sd else 0.0
    peak = values[0]
    max_dd = 0.0
    for v in values:
        peak = max(peak, v)
        max_dd = min(max_dd, v / peak - 1.0)
    return {"cagr": cagr, "sharpe": sharpe, "max_dd": max_dd,
            "final": values[-1], "periods": len(values)}


def buy_and_hold(days: list[str], closes: dict[str, float]) -> dict:
    curve = []
    shares = int(ALLOCATION // closes[days[0]])
    cash = ALLOCATION - shares * closes[days[0]] - one_way_cost(
        closes[days[0]], shares, FIXED_PER_SHARE, FIXED_MIN)
    for d in days:
        curve.append((d, cash + shares * closes[d]))
    return metrics(curve)


def load_all(start: date, end: date):
    spy = load_closes("SPY", start, end)
    qqq = load_closes("QQQ", start, end)
    tqqq = load_closes("TQQQ", start, end)
    return spy, qqq, tqqq


def tradable_days(spy_sma: dict, qqq: dict, tqqq: dict, since: str) -> list[str]:
    days = sorted(set(spy_sma) & set(qqq) & set(tqqq))
    return [d for d in days if d >= since]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--window", type=int, default=200)
    p.add_argument("--buy-band", type=float, default=0.04)
    p.add_argument("--sell-band", type=float, default=0.03)
    p.add_argument("--since", default=TQQQ_INCEPTION)
    p.add_argument("--detail", action="store_true")
    p.add_argument("--grid", action="store_true")
    args = p.parse_args()

    spy, qqq, tqqq = load_all(date(1993, 1, 1), date.today())

    if args.grid:
        windows = (150, 175, 200, 225, 250)
        buy_bands = (0.02, 0.03, 0.04, 0.05, 0.06)
        sell_bands = (0.01, 0.02, 0.03, 0.04, 0.05)
        print(f"grid: {len(windows)}x{len(buy_bands)}x{len(sell_bands)} = "
              f"{len(windows) * len(buy_bands) * len(sell_bands)} combos, "
              f"since {args.since}\n")
        smas = {w: trailing_sma(spy, w) for w in windows}
        rows = []
        for w in windows:
            days = tradable_days(smas[w], qqq, tqqq, args.since)
            for bb in buy_bands:
                for sb in sell_bands:
                    res = simulate(days, smas[w], spy, qqq, tqqq, bb, sb)
                    m = metrics(res["curve"])
                    rows.append((w, bb, sb, m, res["switches"]))
        rows.sort(key=lambda r: -r[3]["sharpe"])
        print(f"{'window':>6} {'buy':>6} {'sell':>6} {'cagr':>8} {'sharpe':>7} "
              f"{'maxdd':>8} {'switches':>9}")
        for w, bb, sb, m, sw in rows[:15]:
            print(f"{w:>6} {bb:>6.0%} {sb:>6.0%} {m['cagr']:>8.1%} "
                  f"{m['sharpe']:>7.2f} {m['max_dd']:>8.1%} {sw:>9}")
        print("...")
        for w, bb, sb, m, sw in rows[-10:]:
            print(f"{w:>6} {bb:>6.0%} {sb:>6.0%} {m['cagr']:>8.1%} "
                  f"{m['sharpe']:>7.2f} {m['max_dd']:>8.1%} {sw:>9}")
        sharpes = [r[3]["sharpe"] for r in rows]
        print(f"\nsharpe across {len(rows)} combos: "
              f"min {min(sharpes):.2f}  median {statistics.median(sharpes):.2f}  "
              f"max {max(sharpes):.2f}  stdev {statistics.pstdev(sharpes):.2f}")
        headline = next(r for r in rows if r[0] == 200 and r[1] == 0.04 and r[2] == 0.03)
        rank = rows.index(headline) + 1
        print(f"published combo (200, +4%, -3%): rank {rank} of {len(rows)} by Sharpe, "
              f"cagr {headline[3]['cagr']:.1%}  sharpe {headline[3]['sharpe']:.2f}  "
              f"maxdd {headline[3]['max_dd']:.1%}")
        return 0

    sma = trailing_sma(spy, args.window)
    days = tradable_days(sma, qqq, tqqq, args.since)
    print(f"{len(days)} sessions, {days[0]} -> {days[-1]}")
    res = simulate(days, sma, spy, qqq, tqqq, args.buy_band, args.sell_band)
    m = metrics(res["curve"])
    print(f"TQQQ/QQQ {args.window}d band +{args.buy_band:.0%}/-{args.sell_band:.0%}: "
          f"cagr {m['cagr']:.1%}  sharpe {m['sharpe']:.2f}  maxdd {m['max_dd']:.1%}  "
          f"switches {res['switches']}")
    for label, closes in (("buy-and-hold TQQQ", tqqq), ("buy-and-hold QQQ", qqq)):
        bm = buy_and_hold(days, closes)
        print(f"{label:<20} cagr {bm['cagr']:.1%}  sharpe {bm['sharpe']:.2f}  "
              f"maxdd {bm['max_dd']:.1%}")

    if args.detail:
        for cut, label in (("2020-03-01", "through COVID crash (to 2020-03-01)"),
                            ("2022-01-01", "through 2022 bear market start"),
                            ("2023-01-01", "through 2022 bear market end")):
            sub = [d for d in days if d < cut]
            if len(sub) < 50:
                continue
            sm = metrics(simulate(sub, sma, spy, qqq, tqqq,
                                   args.buy_band, args.sell_band)["curve"])
            print(f"  {label:<38} cagr {sm['cagr']:>7.1%}  sharpe {sm['sharpe']:>6.2f}  "
                  f"maxdd {sm['max_dd']:>7.1%}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
