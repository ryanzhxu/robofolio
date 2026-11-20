"""Real sector labels for the corpus, from SEC SIC codes.

The price corpus is prices only, so a sector-neutral signal has nothing
to neutralise against until something supplies the labels. This does.

## Why SIC from the SEC, and not a sector field from a data vendor

Two reasons, and the second is the one that matters:

1. It is free and needs no key. GICS is licensed; yfinance's `sector`
   field would be ~3,200 separate requests against an endpoint that is
   rate-limited and increasingly auth-gated.

2. **One request gets all of them.** The SEC's Financial Statement Data
   Sets publish `sub.txt` with `cik`, `name` and `sic` for every filer
   in a quarter. A single 60 MB zip covers the whole market, where the
   per-symbol route is thousands of calls that can half-fail and leave a
   partially-labelled universe -- which in a sector-neutral backtest does
   not error, it just quietly neutralises against the wrong thing.

The ticker to CIK map comes from `company_tickers.json`, already in the
monorepo's SEC cache.

## The point-in-time caveat, stated because it is the same trap as prices

The labels are as of the quarter downloaded, applied to the whole
history. A company that changed its SIC code is labelled by where it
ended up, which is hindsight. This is far milder than the equivalent
problem in prices -- SIC codes are sticky and the bias has no obvious
direction, where an adjusted price is restated on every dividend -- but
it is not zero, and a result that depended on it would be wrong.

The quarter used is recorded in the cache file so a result can be
reproduced against the same labels.

## Grouping: SIC divisions, with the two huge ones split

Raw 4-digit SIC is far too fine to neutralise against -- most codes
would hold one or two names, and demeaning a group of one removes the
signal entirely rather than the sector. The ten standard SIC divisions
are too coarse in the other direction: "Manufacturing" is 2000-3999 and
holds both pharmaceuticals and steel, and "Services" holds both software
and hospitals.

So the divisions are used, with Manufacturing and Services split along
the lines where they stop describing one business -- drugs apart from
chemicals, software apart from business services. That lands at ~20
groups, roughly GICS industry-group granularity.

Usage:
    python3 research/sectors.py                 # build the cache
    python3 research/sectors.py --quarter 2026q2
    python3 research/sectors.py --show          # group counts
"""

import argparse
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

SEC_CACHE = (
    Path.home() / "Developer" / "finance-monorepo" / "backtesting" / "cache" / "sec_edgar"
)
TICKERS = SEC_CACHE / "company_tickers.json"
CACHE = Path(__file__).resolve().parent / "data" / "sic_sectors.json"
DEFAULT_QUARTER = "2026q2"
DERA = "https://www.sec.gov/files/dera/data/financial-statement-data-sets/{quarter}.zip"
# The SEC asks for a contact address rather than a generic agent.
USER_AGENT = "robofolio-research ryan.xu282@gmail.com"

# (inclusive_low, inclusive_high, group). Ordered; the first match wins, so
# the narrow ranges carved out of Manufacturing and Services come first.
_BUCKETS: tuple[tuple[int, int, str], ...] = (
    (2833, 2836, "pharma-biotech"),
    (8000, 8099, "health-services"),
    (3570, 3579, "computer-hardware"),
    (3674, 3674, "semiconductors"),
    (3660, 3699, "electronics"),
    (7370, 7379, "software-it"),
    (3812, 3851, "instruments-devices"),
    (100, 999, "agriculture"),
    (1000, 1099, "metal-mining"),
    (1200, 1399, "oil-gas-coal"),
    (1400, 1499, "metal-mining"),
    (1500, 1799, "construction"),
    (2000, 2199, "food-beverage-tobacco"),
    (2200, 2399, "textiles-apparel"),
    (2400, 2699, "wood-paper-print"),
    (2700, 2799, "wood-paper-print"),
    (2800, 2899, "chemicals"),
    (2900, 2999, "petroleum-refining"),
    (3000, 3399, "materials-metals"),
    (3400, 3569, "machinery"),
    (3580, 3659, "machinery"),
    (3700, 3799, "transport-equipment"),
    (3800, 3999, "instruments-devices"),
    (4000, 4299, "transport"),
    (4400, 4799, "transport"),
    (4800, 4899, "telecom"),
    (4900, 4999, "utilities"),
    (5000, 5199, "wholesale"),
    (5200, 5999, "retail"),
    (6000, 6199, "banks-credit"),
    (6200, 6299, "capital-markets"),
    (6300, 6499, "insurance"),
    (6500, 6599, "real-estate"),
    (6798, 6798, "real-estate"),
    (6700, 6799, "holding-investment"),
    (7000, 7099, "lodging"),
    (7200, 7369, "business-services"),
    (7380, 7399, "business-services"),
    (7800, 7999, "media-entertainment"),
    (8200, 8399, "education-social"),
    (8600, 8999, "professional-services"),
)


def group_for(sic: int) -> str:
    """The sector group a 4-digit SIC code falls in, or 'other'.

    'other' is a real bucket rather than a dropped row: 6770 (blank
    checks) and 9995 (non-classifiable) are common enough in EDGAR that
    dropping them would thin the universe, and they are genuinely a
    cohort -- just not an industry one.
    """
    for low, high, name in _BUCKETS:
        if low <= sic <= high:
            return name
    return "other"


def ticker_to_cik() -> dict[str, int]:
    if not TICKERS.exists():
        print(f"ticker map not found at {TICKERS}", file=sys.stderr)
        raise SystemExit(1)
    rows = json.loads(TICKERS.read_text())
    return {row["ticker"].upper(): int(row["cik_str"]) for row in rows.values()}


def cik_to_sic(quarter: str) -> dict[int, int]:
    """CIK to SIC for every filer in one quarter, from the DERA zip.

    Streamed through memory rather than written to disk: it is read once
    to build a cache that is three orders of magnitude smaller, so
    keeping the 60 MB input would be keeping the wrapper and throwing
    away the contents.
    """
    url = DERA.format(quarter=quarter)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    print(f"fetching {url} ...", flush=True)
    raw = urllib.request.urlopen(request, timeout=180).read()
    print(f"  {len(raw) / 1e6:.0f} MB")

    out: dict[int, int] = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        with archive.open("sub.txt") as handle:
            text = io.TextIOWrapper(handle, encoding="utf-8", errors="replace")
            header = next(text).rstrip("\n").split("\t")
            cik_at, sic_at = header.index("cik"), header.index("sic")
            for line in text:
                fields = line.rstrip("\n").split("\t")
                if len(fields) <= max(cik_at, sic_at):
                    continue
                sic = fields[sic_at].strip()
                if not sic.isdigit():
                    continue
                out[int(fields[cik_at])] = int(sic)
    return out


def build(quarter: str) -> dict:
    tickers = ticker_to_cik()
    sics = cik_to_sic(quarter)
    labels = {}
    for symbol, cik in tickers.items():
        sic = sics.get(cik)
        if sic is not None:
            labels[symbol] = {"sic": sic, "group": group_for(sic)}
    return {
        "source": DERA.format(quarter=quarter),
        "quarter": quarter,
        "filers_in_quarter": len(sics),
        "tickers_known": len(tickers),
        "labelled": len(labels),
        "note": (
            "Labels are as of the quarter above, applied to all history. SIC "
            "codes are sticky, but a company that reclassified is labelled by "
            "where it ended up."
        ),
        "labels": labels,
    }


def load() -> dict[str, str]:
    """{symbol: group}. Empty if the cache has not been built."""
    if not CACHE.exists():
        return {}
    body = json.loads(CACHE.read_text())
    return {symbol: row["group"] for symbol, row in body["labels"].items()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--quarter", default=DEFAULT_QUARTER)
    parser.add_argument("--show", action="store_true", help="print group counts from the cache")
    args = parser.parse_args()

    if args.show:
        labels = load()
        if not labels:
            print(f"no cache at {CACHE}; run without --show first", file=sys.stderr)
            return 1
        counts: dict[str, int] = {}
        for group in labels.values():
            counts[group] = counts.get(group, 0) + 1
        for group, count in sorted(counts.items(), key=lambda kv: -kv[1]):
            print(f"  {group:<24}{count:>6}")
        print(f"  {'TOTAL':<24}{len(labels):>6} tickers in {len(counts)} groups")
        return 0

    body = build(args.quarter)
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n")
    print(f"  {body['filers_in_quarter']} filers, {body['tickers_known']} tickers known")
    print(f"  labelled {body['labelled']} -> {CACHE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
