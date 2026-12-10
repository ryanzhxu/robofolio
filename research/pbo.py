"""Probability of Backtest Overfitting (CSCV) on the 144-cell feature screen.

`research/screen.py` already answered "did any cell clear a family-wise
bar" (no, except a mega-cap regime artefact -- see `research/backtest.py`'s
docstring). This asks a related but distinct question with a formal tool
rather than an informal regime split: **if you had picked the best-looking
cell in-sample, how often would it have disappointed out-of-sample?**

That is Bailey, Borwein, Lopez de Prado & Zhu's Combinatorially Symmetric
Cross-Validation (CSCV), "The Probability of Backtest Overfitting" (2017).
Method: split the period-return series into `S` contiguous blocks, form
every way of using half the blocks as in-sample (IS) and the other half as
out-of-sample (OOS) -- `C(S, S/2)` combinations. In each one, pick the cell
with the best IS Sharpe, then find that same cell's OOS rank among all 144.
If the IS winner is consistently below the OOS median, the selection
process -- not any single cell -- is what is overfit.

## Why this needs a re-run, not the screen's own output

`screen.py` only ever wrote `nullrun.metrics(...)` -- annualised summary
stats -- to its JSONL, and discarded the underlying period-by-period
return series once each cell's p-value was computed. CSCV needs those raw
per-period returns, aligned across all 144 cells by period index (every
cell uses the same `HOLD=10`/`POSITIONS=20`, so the walk-forward loop in
`backtest.run` produces identically-timed periods regardless of which
feature or signal scores the ranking). So this re-runs only the 144 real
cells (no null replicas -- CSCV doesn't need them), capturing
`Result.periods` this time instead of throwing it away.

Usage:
    python3 research/pbo.py --out ~/out/pbo_v2.json
    python3 research/pbo.py --out ~/out/pbo_v2.json --blocks 10   # faster, coarser
"""

import argparse
import itertools
import json
import math
import multiprocessing as mp
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research import backtest as bt  # noqa: E402
from research import features as ft  # noqa: E402
from research.screen import HOLD, LOOKBACKS, POSITIONS, SIGNALS, cell_id  # noqa: E402

_SHARED: dict = {}


def _init(shared: dict) -> None:
    global _SHARED
    _SHARED = shared


def _work(task):
    feature, lookback, reverse, signal = task
    s = _SHARED
    spec = bt.Spec(lookback=lookback, hold=HOLD, positions=POSITIONS,
                   signal=signal, reverse=reverse)
    result = bt.run(
        s["closes"], s["days"], spec, s["allocation"], s["per_share"],
        s["minimum"], sector_of=s["sector_of"], returns={}, universe=None,
        volumes=s["volumes"], lows=s["lows"], scorer=ft.FEATURES[feature],
    )
    return cell_id(feature, lookback, reverse, signal), {d: net for d, net, _b in result.periods}


def block_bounds(total: int, blocks: int) -> list[tuple[int, int]]:
    """`blocks` contiguous, roughly equal-sized slices covering `total` periods."""
    base, extra = divmod(total, blocks)
    bounds, start = [], 0
    for i in range(blocks):
        size = base + (1 if i < extra else 0)
        bounds.append((start, start + size))
        start += size
    return bounds


def sharpe(returns: list[float]) -> float:
    if len(returns) < 2:
        return 0.0
    sd = statistics.pstdev(returns)
    return statistics.fmean(returns) / sd if sd else 0.0


def cscv(matrix: dict[str, list[float]], blocks: int) -> dict:
    """Bailey et al.'s PBO. `matrix` is cell_id -> period returns, all equal length."""
    cells = sorted(matrix)
    total = len(matrix[cells[0]])
    bounds = block_bounds(total, blocks)
    half = blocks // 2
    logits = []
    overfit = 0
    combos = 0
    for is_blocks in itertools.combinations(range(blocks), half):
        is_blocks = set(is_blocks)
        is_idx = [i for b in is_blocks for i in range(*bounds[b])]
        oos_idx = [i for b in range(blocks) if b not in is_blocks for i in range(*bounds[b])]
        is_sharpes = {c: sharpe([matrix[c][i] for i in is_idx]) for c in cells}
        oos_sharpes = {c: sharpe([matrix[c][i] for i in oos_idx]) for c in cells}
        winner = max(cells, key=lambda c: is_sharpes[c])
        rank = sorted(oos_sharpes.values()).index(oos_sharpes[winner]) + 1
        omega = rank / (len(cells) + 1)
        omega = min(max(omega, 1e-6), 1 - 1e-6)
        logit = math.log(omega / (1 - omega))
        logits.append(logit)
        if logit <= 0:
            overfit += 1
        combos += 1
    return {
        "blocks": blocks, "combos": combos,
        "pbo": overfit / combos,
        "logit_mean": statistics.fmean(logits),
        "logit_median": statistics.median(logits),
    }


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--workers", type=int, default=0)
    p.add_argument("--blocks", type=int, default=16)
    p.add_argument("--start", default="2019-03-01")
    p.add_argument("--end", default="2026-07-10")
    p.add_argument("--allocation", type=float, default=100_000.0)
    p.add_argument("--out", required=True)
    args = p.parse_args()

    workers = args.workers or os.cpu_count() or 1
    print(f"corpus {bt.CORPUS}")
    t0 = time.time()
    closes, volumes, lows = bt.load()
    days = bt.sessions(closes)
    if args.start:
        days = [d for d in days if d >= args.start]
    if args.end:
        days = [d for d in days if d < args.end]
    print(f"  load {time.time() - t0:.0f}s, {len(closes)} symbols, "
          f"{len(days)} sessions {days[0]} -> {days[-1]}")

    labels = bt.sectors.load()
    sector_of = {s: g for s, g in (labels or {}).items() if s in closes}

    cells = [(f, lb, rev, sig)
             for f in ft.FEATURES for lb in LOOKBACKS
             for rev in (False, True) for sig in SIGNALS]
    print(f"  re-running {len(cells)} real cells (no null replicas needed for CSCV)")

    shared = {
        "closes": closes, "volumes": volumes, "lows": lows, "days": days,
        "allocation": args.allocation, "per_share": bt.FIXED_PER_SHARE,
        "minimum": bt.FIXED_MIN, "sector_of": sector_of,
    }
    ctx = mp.get_context("fork")
    started = time.time()
    by_cell: dict[str, dict[str, float]] = {}
    lookback_of: dict[str, int] = {}
    with ctx.Pool(workers, initializer=_init, initargs=(shared,)) as pool:
        for n, ((feature, lookback, reverse, signal), (cid, returns)) in enumerate(
                zip(cells, pool.imap(_work, cells)), 1):
            by_cell[cid] = returns
            lookback_of[cid] = lookback
            print(f"  [{n:>3}/{len(cells)}] {cid}", flush=True)

    # A cell's `entry_day` grid is `days[lookback], days[lookback+hold], ...`
    # -- fixed by `lookback` alone, since hold/positions are constant across
    # the whole screen. Two cells with different lookbacks therefore step
    # through `days` out of phase and share close to *no* calendar dates --
    # confirmed empirically (0 of ~180 dates in common across lookbacks 10
    # vs 21 vs 63). CSCV needs one common period grid, so it runs once per
    # lookback bucket (48 cells each: 12 features x 2 tails x 2 signals)
    # rather than pooling all 144 -- comparing across lookbacks is simply a
    # different question CSCV doesn't answer.
    results = {}
    for lookback in LOOKBACKS:
        bucket = {c: v for c, v in by_cell.items() if lookback_of[c] == lookback}
        lengths = {len(v) for v in bucket.values()}
        common_days = sorted(set.intersection(*(set(v) for v in bucket.values())))
        if len(lengths) != 1:
            print(f"  lookback {lookback}: cells disagree on period count "
                  f"{sorted(lengths)}; aligning on {len(common_days)} common dates",
                  file=sys.stderr)
        matrix = {c: [bucket[c][d] for d in common_days] for c in bucket}
        result = cscv(matrix, args.blocks)
        result["cells"] = len(matrix)
        result["periods"] = len(common_days)
        results[str(lookback)] = result
        print(f"  lookback {lookback}: PBO = {result['pbo']:.3f} over "
              f"{result['combos']} combinations (logit mean {result['logit_mean']:+.3f})")

    output = {"by_lookback": results, "corpus": str(bt.CORPUS), "window": [days[0], days[-1]]}
    print(f"  backtests + CSCV done in {(time.time() - started) / 60:.1f}m -> {args.out}")
    Path(args.out).write_text(json.dumps(output, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
