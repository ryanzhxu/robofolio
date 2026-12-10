"""How much of the free_price universe has SEC EDGAR fundamentals cached.

The screen's own conclusion (`research/backtest.py`'s docstring) is that
the next move needs different *data* -- fundamentals, highs, intraday --
not another feature cut of daily price/volume/lows. This checks whether
that data is actually sitting ready to use before anyone designs a
fundamentals screen around it:
`~/Developer/finance-monorepo/backtesting/cache/sec_edgar/companyfacts/`.

Three questions, in order of how much they'd block a real screen:
1. **Ticker coverage** -- of the symbols in the free_price universe, how
   many map to a CIK with a cached companyfacts file at all.
2. **Field coverage** -- of the covered names, how many actually carry
   the handful of tags a cross-sectional fundamentals screen would start
   from (revenue, net income, EPS, assets).
3. **Recency** -- of those, how many have a filing within the last ~15
   months (a name whose latest filing is older than that is not
   point-in-time comparable to the rest without point-in-time care this
   script does not attempt).

Usage:
    python3 research/edgar_coverage.py --universe free_price_v1
"""

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from research import backtest as bt  # noqa: E402

EDGAR_ROOT = Path.home() / "Developer" / "finance-monorepo" / "backtesting" / "cache" / "sec_edgar"
CORE_TAGS = (
    ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"),
    ("NetIncomeLoss",),
    ("Assets",),
    ("EarningsPerShareDiluted", "EarningsPerShareBasic"),
)
RECENT_DAYS = 455  # ~15 months: a late 10-K plus a quarter's grace


def load_ticker_to_cik(edgar_root: Path) -> dict[str, str]:
    data = json.loads((edgar_root / "company_tickers.json").read_text())
    out = {}
    for row in data.values():
        ticker = str(row.get("ticker", "")).upper()
        cik = row.get("cik_str")
        if ticker and cik is not None:
            out[ticker] = f"{int(cik):010d}"
    return out


def has_any_tag(facts: dict, tag_group: tuple[str, ...]) -> bool:
    usgaap = facts.get("facts", {}).get("us-gaap", {})
    return any(tag in usgaap for tag in tag_group)


def most_recent_end(facts: dict, tag_group: tuple[str, ...]) -> str | None:
    usgaap = facts.get("facts", {}).get("us-gaap", {})
    ends = []
    for tag in tag_group:
        for unit_rows in usgaap.get(tag, {}).get("units", {}).values():
            ends += [row.get("end") for row in unit_rows if row.get("end")]
    return max(ends) if ends else None


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--corpus-dir", type=Path, default=None,
                    help="defaults to ROBOFOLIO_CORPUS_DIR or research/backtest.py's CORPUS")
    p.add_argument("--edgar-root", type=Path, default=EDGAR_ROOT,
                    help="directory holding company_tickers.json and companyfacts/")
    args = p.parse_args()

    corpus_dir = args.corpus_dir or bt.CORPUS
    symbols = sorted(p.stem for p in corpus_dir.glob("*.csv"))
    print(f"universe: {len(symbols)} symbols in {corpus_dir}")

    ticker_to_cik = load_ticker_to_cik(args.edgar_root)
    print(f"EDGAR ticker index: {len(ticker_to_cik)} tickers")

    # The per-company API caches a bare "<cik>.json"; SEC's bulk
    # companyfacts.zip names the same file "CIK<cik>.json". Both are the
    # same data under a different filename convention, so try both rather
    # than assume which source populated `edgar_root`.
    covered, missing = [], []
    for sym in symbols:
        cik = ticker_to_cik.get(sym)
        path = None
        if cik:
            for candidate in (f"{cik}.json", f"CIK{cik}.json"):
                candidate_path = args.edgar_root / "companyfacts" / candidate
                if candidate_path.exists():
                    path = candidate_path
                    break
        if path:
            covered.append((sym, path))
        else:
            missing.append(sym)

    print(f"\nticker coverage: {len(covered)}/{len(symbols)} "
          f"({len(covered) / max(len(symbols), 1):.1%}) have a cached companyfacts file")
    if missing:
        print(f"  {len(missing)} missing, e.g. {missing[:10]}")

    core_ok, stale, field_gaps = [], [], []
    cutoff = (date.today() - timedelta(days=RECENT_DAYS)).isoformat()
    for sym, path in covered:
        try:
            facts = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            field_gaps.append((sym, f"unreadable: {error}"))
            continue
        gaps = [group[0] for group in CORE_TAGS if not has_any_tag(facts, group)]
        if gaps:
            field_gaps.append((sym, f"missing {gaps}"))
            continue
        latest = max(
            (most_recent_end(facts, group) for group in CORE_TAGS),
            default=None,
        )
        if latest is None or latest < cutoff:
            stale.append((sym, latest))
            continue
        core_ok.append(sym)

    print(f"\nfield coverage (revenue, net income, assets, EPS all present): "
          f"{len(core_ok) + len(stale)}/{len(covered)}")
    if field_gaps:
        print(f"  {len(field_gaps)} covered tickers missing a core tag, "
              f"e.g. {field_gaps[:5]}")
    print(f"recency (latest filing within {RECENT_DAYS}d / {cutoff}): "
          f"{len(core_ok)}/{len(core_ok) + len(stale)} of field-complete names")
    if stale:
        print(f"  {len(stale)} stale, e.g. {stale[:5]}")

    print(f"\nUSABLE RIGHT NOW for a point-in-time-naive cross-sectional "
          f"fundamentals screen: {len(core_ok)}/{len(symbols)} "
          f"({len(core_ok) / max(len(symbols), 1):.1%}) of the free_price universe")
    return 0


if __name__ == "__main__":
    sys.exit(main())
