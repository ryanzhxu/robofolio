"""Gate: can a fundamentals arm actually be built from live SEC data?

Throwaway-in-spirit, committed because the answer has to be reproducible.
`research/edgar_coverage.py` measures the *cached* companyfacts on this
laptop, which the live arm will never read -- the design has the trading
box fetch from SEC itself. This measures what that fetch would actually
get, from wherever it runs.

Three questions, in the order that would block a real screen:

1. **Ticker -> CIK.** How many of the universe's symbols map to a CIK at
   all, via SEC's own `company_tickers.json`.
2. **Field coverage.** Of those, how many carry the four tags a
   cross-sectional value screen starts from -- revenue, net income,
   assets, diluted EPS.
3. **Recency.** How many have a 10-K or 10-Q *filed* within the last 15
   months. Point-in-time correctness needs the `filed` date, not the
   fiscal period end, and this is the field that makes the arm's
   lookahead test possible at all.

SEC wants a declared User-Agent and rate-limits to ~10 requests/second.
Measured 2026-12-19: 200 with a UA, 403 without, ~0.3-0.5s for a 3.9MB
companyfacts payload.

`--sample N` answers the go/no-go question without pulling ~1GB: the
decision is "is there a cross-section here", and a random sample of 60
settles that to within a few points. Omit it for the real number.

Usage:
    python3 research/edgar_live_gate.py --sample 60
    python3 research/edgar_live_gate.py            # all of them
"""

import argparse
import json
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner.universe import UNIVERSE  # noqa: E402

UA = "robofolio research ryan.xu282@gmail.com"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

# What a plain value composite needs: an earnings yield and a return on
# assets. Each entry is a tuple of acceptable tag spellings -- SEC lets a
# filer report revenue under either name and both are common.
CORE_TAGS = (
    ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"),
    ("NetIncomeLoss",),
    ("Assets",),
    ("EarningsPerShareDiluted", "EarningsPerShareBasic"),
)
RECENT_MONTHS = 15
PAUSE = 0.12  # ~8 req/s, inside SEC's ~10/s


def _get(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def ticker_to_cik() -> dict[str, int]:
    """SEC's own ticker->CIK map, keyed by the spelling SEC uses."""
    raw = _get(TICKERS_URL)
    return {row["ticker"]: int(row["cik_str"]) for row in raw.values()}


def _sec_spelling(symbol: str) -> str:
    """SEC writes share classes with a hyphen, like the data providers.

    Kept as a named function rather than inlined because IBKR spells the
    same thing with a space (`BRK B`), and conflating the two is a bug
    this project has already paid for once.
    """
    return symbol.upper()


def latest_filed(facts: dict) -> tuple[set[str], str | None]:
    """(which CORE_TAGS are present, the most recent 10-K/10-Q filed date)."""
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    present, newest = set(), None
    for group in CORE_TAGS:
        for tag in group:
            units = us_gaap.get(tag, {}).get("units", {})
            for values in units.values():
                for value in values:
                    if value.get("form") not in ("10-K", "10-Q"):
                        continue
                    filed = value.get("filed")
                    if not filed:
                        continue
                    present.add(group[0])
                    if newest is None or filed > newest:
                        newest = filed
            if group[0] in present:
                break
    return present, newest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int, default=0,
                        help="measure a random N symbols instead of all")
    parser.add_argument("--seed", type=int, default=20261220)
    args = parser.parse_args()

    symbols = sorted(UNIVERSE)
    print(f"universe: {len(symbols)} symbols")

    try:
        cik_map = ticker_to_cik()
    except urllib.error.HTTPError as exc:
        print(f"FAILED to read SEC's ticker map: {exc}")
        return 1
    print(f"SEC ticker map: {len(cik_map)} tickers")

    resolved = {s: cik_map[_sec_spelling(s)] for s in symbols if _sec_spelling(s) in cik_map}
    missing = [s for s in symbols if s not in resolved]
    print(f"\n1. ticker -> CIK: {len(resolved)}/{len(symbols)}")
    if missing:
        print(f"   unresolved: {', '.join(missing)}")

    checked = sorted(resolved)
    if args.sample and args.sample < len(checked):
        random.Random(args.seed).shuffle(checked)
        checked = sorted(checked[:args.sample])
        print(f"\n   sampling {len(checked)} of {len(resolved)} (seed {args.seed})")

    cutoff = (date.today() - timedelta(days=RECENT_MONTHS * 30)).isoformat()
    full, recent, errors, stale = [], [], [], []
    for i, symbol in enumerate(checked, 1):
        try:
            facts = _get(FACTS_URL.format(cik=resolved[symbol]))
        except Exception as exc:  # noqa: BLE001 - any failure is "no data"
            errors.append(f"{symbol} ({type(exc).__name__})")
            time.sleep(PAUSE)
            continue
        present, newest = latest_filed(facts)
        if len(present) == len(CORE_TAGS):
            full.append(symbol)
            if newest and newest >= cutoff:
                recent.append(symbol)
            else:
                stale.append(f"{symbol} (latest {newest})")
        time.sleep(PAUSE)
        if i % 20 == 0:
            print(f"   ... {i}/{len(checked)}")

    n = len(checked)
    print(f"\n2. all four tags present: {len(full)}/{n}")
    print(f"3. filed within {RECENT_MONTHS} months: {len(recent)}/{n}  (cutoff {cutoff})")
    if stale:
        print(f"   stale: {', '.join(stale[:10])}")
    if errors:
        print(f"   fetch errors: {', '.join(errors[:10])}")

    usable = len(recent) / n if n else 0.0
    print(f"\nusable for a cross-sectional rank: {usable:.0%} of those checked")
    # 20 positions out of a sector-neutral rank needs a few hundred names
    # to rank, not twenty -- a sector median needs peers.
    print("VERDICT:", "enough to rank" if usable >= 0.80 else "THIN - reconsider the arm")
    return 0


if __name__ == "__main__":
    sys.exit(main())
