"""Measures whether a corrected near-support rule would find anything.

A diagnostic, not strategy. It places no orders and touches no database.
It runs daily because the thing it measures is a *rate*, and the first
run found exactly one qualifying name out of 98 -- a rate estimated from
a single observation is not a rate. A week of runs turns 1/98 into a
distribution, and that distribution is what decides whether the
infrastructure in the design is worth building at all.

Its job is to answer, with numbers, the two questions the buy-zone design
(docs/superpowers/specs/2026-11-15-near-support-buy-zone-screen-design.md)
says must be settled *before* anything is built:

  1. How much of a broad universe does the service actually have data
     for? A live test saw 40 symbols submitted and 23 come back, and the
     deployed Worker has no filter that removes a name -- only a
     catch/continue around the per-symbol fetch. If that gap is provider
     coverage, it is a worse problem than any rule bug and no amount of
     universe widening fixes it.

  2. Would the corrected rule find candidates, and how many per day?

It answers both without touching the server, which is the point.
`/entry` already returns `support_levels`, `resistance_levels` and
`current_price`, so the decision rule can be recomputed locally over
hundreds of names and compared against what the service actually said.
No deploy, no risk, and the result either justifies the change or kills
it.

## The rule, as deployed

From the Worker's `chooseEntryAssessment`:

    support     = support_levels[0]      # sorted ASCENDING  -> deepest low
    resistance  = resistance_levels[0]   # sorted DESCENDING -> highest high
    nearSupport    = price <= support * 1.03
    nearResistance = price >= resistance * 0.985
    overextended   = rsi > 75
    buy_now = not overextended and not nearResistance
              and nearSupport and (rsi is None or rsi <= 60)

`support_levels[0]` being the *deepest* of the 20/50/90-bar lows is the
suspected defect: "near support" ends up measured against the ~3-month
low rather than the support price is actually resting on.

## The variants compared

  prod      - exactly as above, the baseline
  nearest   - support = the highest level at or below price (the fix)
  both      - nearest support AND nearest resistance, to test whether
              "fixing" resistance symmetrically re-closes the gate

The third matters because `nearResistance` is evaluated *before*
`nearSupport`, so making it fire more often could cancel the fix. The
design demands this be settled by measurement rather than argument.

RSI is not a response field; it is embedded in `reason` ("RSI 61 - ...").
Parsed out, and an unparseable value is treated as absent, which mirrors
the Worker's own `rsi14 == null` handling rather than guessing a number.

Usage:
    python3 deploy/buy_zone_probe.py [--workers N] [--limit N]
"""

import argparse
import concurrent.futures
import os
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import http  # noqa: E402
from runner.config import load_config  # noqa: E402

NEAR_SUPPORT_MULT = Decimal("1.03")
NEAR_RESISTANCE_MULT = Decimal("0.985")
OVERBOUGHT_RSI = 75
AGGRESSIVE_MAX_RSI = 60

# A diversified sample of liquid US names, deliberately NOT the proposed
# production universe -- this is a measurement sample, chosen to span
# sectors and to include names well off their highs, since those are
# where a near-support rule should fire. The hit *rate* is what
# extrapolates to a real universe, not the absolute count.
SAMPLE = [
    # mega-cap tech (expected: near highs, should NOT fire)
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "ORCL", "CRM", "ADBE",
    # financials
    "JPM", "BAC", "WFC", "GS", "MS", "C", "SCHW", "AXP", "USB", "PNC",
    # healthcare / pharma
    "JNJ", "PFE", "MRK", "ABBV", "LLY", "BMY", "GILD", "AMGN", "CVS", "UNH",
    # consumer staples
    "KO", "PEP", "PG", "CL", "KMB", "GIS", "K", "HSY", "MO", "KHC",
    # consumer discretionary / retail
    "WMT", "TGT", "COST", "HD", "LOW", "NKE", "SBUX", "MCD", "DG", "DLTR",
    # energy
    "XOM", "CVX", "COP", "SLB", "HAL", "OXY", "DVN", "EOG", "PSX", "VLO",
    # industrials
    "CAT", "DE", "BA", "GE", "HON", "MMM", "UPS", "FDX", "LMT", "RTX",
    # materials
    "LIN", "APD", "SHW", "NEM", "FCX", "DOW", "LYB", "MOS", "CF", "PPG",
    # telecom / media / utilities
    "T", "VZ", "TMUS", "DIS", "CMCSA", "NEE", "DUK", "SO", "D", "AEP",
    # beaten-down / high-beta (expected: most likely to fire)
    "INTC", "PYPL", "SNAP", "ROKU", "CHWY", "F", "GM", "WBA", "MRNA", "ZM",
]


def rsi_from_reason(reason: str) -> int | None:
    """The RSI the service embedded in its prose, or None if not stated."""
    match = re.search(r"RSI\s+(\d+)", reason or "")
    return int(match.group(1)) if match else None


def nearest_at_or_below(levels: list[Decimal], price: Decimal) -> Decimal | None:
    candidates = [v for v in levels if v <= price]
    return max(candidates) if candidates else None


def nearest_at_or_above(levels: list[Decimal], price: Decimal) -> Decimal | None:
    candidates = [v for v in levels if v >= price]
    return min(candidates) if candidates else None


def qualifies(
    price: Decimal,
    support: Decimal | None,
    resistance: Decimal | None,
    rsi: int | None,
) -> bool:
    """The deployed buy_now gate, given whichever levels are handed in.

    Mirrors the Worker: a missing RSI is not overextended and does not
    fail the <=60 check. A missing level fails its own test closed --
    absent evidence is not evidence of a dip.
    """
    if support is None:
        return False
    if rsi is not None and rsi > OVERBOUGHT_RSI:
        return False
    if resistance is not None and price >= resistance * NEAR_RESISTANCE_MULT:
        return False
    if price > support * NEAR_SUPPORT_MULT:
        return False
    return rsi is None or rsi <= AGGRESSIVE_MAX_RSI


class Row:
    __slots__ = ("symbol", "ok", "detail", "price", "assessment", "rsi",
                 "prod", "nearest", "both", "near_sup_pct")

    def __init__(self, symbol):
        self.symbol = symbol
        self.ok = False
        self.detail = ""
        self.price = None
        self.assessment = ""
        self.rsi = None
        self.prod = self.nearest = self.both = False
        self.near_sup_pct = None


def probe(base: str, symbol: str) -> Row:
    row = Row(symbol)
    try:
        body = http.post_json(f"{base}/entry", {"symbol": symbol})
    except Exception as exc:
        row.detail = f"{type(exc).__name__}: {exc}"[:60]
        return row

    price = body.get("current_price")
    supports = body.get("support_levels") or []
    resistances = body.get("resistance_levels") or []
    if price is None or not supports or not resistances:
        row.detail = (
            f"no levels (price={price is not None} "
            f"sup={len(supports)} res={len(resistances)})"
        )
        return row

    row.ok = True
    row.price = Decimal(str(price))
    row.assessment = body.get("entry_assessment", "")
    row.rsi = rsi_from_reason(body.get("reason", ""))
    sup = [Decimal(str(v)) for v in supports]
    res = [Decimal(str(v)) for v in resistances]

    deep_sup, high_res = sup[0], res[0]
    near_sup = nearest_at_or_below(sup, row.price)
    near_res = nearest_at_or_above(res, row.price)

    row.prod = qualifies(row.price, deep_sup, high_res, row.rsi)
    row.nearest = qualifies(row.price, near_sup, high_res, row.rsi)
    row.both = qualifies(row.price, near_sup, near_res, row.rsi)
    if near_sup and near_sup > 0:
        row.near_sup_pct = (row.price / near_sup - 1) * 100
    return row


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=5,
                        help="parallel requests; kept low to be polite to the service")
    parser.add_argument("--limit", type=int, default=0, help="only probe the first N symbols")
    args = parser.parse_args()

    base = load_config(os.environ).signals_base
    symbols = list(dict.fromkeys(s.upper() for s in SAMPLE))
    if args.limit:
        symbols = symbols[: args.limit]

    # Dated header in the same shape the other probes use, so
    # daily_digest.todays_entries keeps the whole block together.
    print(f"=== buy zone probe {datetime.now(timezone.utc).isoformat(timespec='seconds')} ===")
    print(f"  base={base}  symbols={len(symbols)}  workers={args.workers}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(lambda s: probe(base, s), symbols))

    usable = [r for r in rows if r.ok]
    missing = [r for r in rows if not r.ok]

    print()
    print("  -- 1. data coverage --")
    print(f"  usable : {len(usable)}/{len(rows)} ({100*len(usable)/max(1,len(rows)):.0f}%)")
    print(f"  missing: {len(missing)}")
    for r in missing:
        print(f"    {r.symbol:6} {r.detail}")

    print()
    print("  -- 2. buy_now hit rate by rule variant --")
    for label, attr in (("prod (deepest support)", "prod"),
                        ("nearest support", "nearest"),
                        ("nearest support + nearest resistance", "both")):
        hits = [r for r in usable if getattr(r, attr)]
        rate = 100 * len(hits) / max(1, len(usable))
        print(f"  {label:38} {len(hits):3}/{len(usable)}  ({rate:4.1f}%)")

    print()
    print("  -- 3. what the fix would unlock --")
    unlocked = [r for r in usable if r.nearest and not r.prod]
    if not unlocked:
        print("  nothing today")
    for r in sorted(unlocked, key=lambda r: r.near_sup_pct or 0):
        print(f"  {r.symbol:6} px={r.price:9.2f} rsi={str(r.rsi):>4} "
              f"+{r.near_sup_pct:4.1f}% over nearest support   "
              f"service said: {r.assessment}")

    lost = [r for r in usable if r.nearest and not r.both]
    print()
    print("  -- 4. would fixing resistance too cancel it --")
    print(f"  qualify under nearest-support but NOT under both: {len(lost)}")
    for r in lost:
        print(f"    {r.symbol:6} would be vetoed by a nearer resistance")

    print()
    print("  -- 5. what the service actually returned --")
    tally: dict[str, int] = {}
    for r in usable:
        tally[r.assessment] = tally.get(r.assessment, 0) + 1
    for k, v in sorted(tally.items(), key=lambda kv: -kv[1]):
        print(f"  {k or '(blank)':34} {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
