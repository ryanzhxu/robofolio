"""Screen every candidate feature against its own random-selection null.

This is the first search this project has run that is allowed to look for
a positive result, because it is the first one with a null attached to
every cell. The history that makes that necessary is in
`research/backtest.py`: four strategies tested, a positive cell that
evaporated when a data defect was fixed, twelve grid cells with zero
out-of-sample persistence, and -- most recently -- the live
configuration's selection shown to be indistinguishable from drawing
names out of a hat.

So the design rule here is that **no cell is reported as interesting on
its own alpha.** A cell is interesting only if its alpha sits outside the
distribution of random selections over the *same eligible set, same
periods, same costs*, and only if it clears a bar that accounts for how
many cells were tried.

## The multiple-testing bar, and why it needs no extra compute

With `K` cells screened, the smallest p-value under the global null is
distributed as the minimum of `K` uniforms, whose expectation is
`1/(K+1)`. So at K=144 a cell with p = 0.01 is *unremarkable* -- that is
roughly what the luckiest of 144 coin-flippers looks like. The bar
reported is the Šidák-corrected one:

    per-cell alpha needed for family-wise 0.05  =  1 - (1 - 0.05)**(1/K)

which at K=144 is about 0.00036. A 1,000-replica null cannot resolve a
p-value that small, so the honest output is "nothing cleared it" or "this
cell is worth spending the holdout on", never "p = 0.0008, significant".

## What is held constant, on purpose

Hold and position count are fixed at the live book's shape (10 sessions,
20 names). The screen varies the *feature*, its lookback, which tail is
bought, and whether the score is sector-demeaned. Adding hold and
breadth would quadruple K and buy nothing: the null result already
showed those knobs have nothing to find on a signal with no information.

`backtest.run`'s eligibility filters run before the scorer, so every cell
ranks the same eligible set. That is what makes one null valid per cell
and keeps cells comparable to each other.

## Autonomy

Writes one JSON line per finished cell, flushed immediately, so a crash
or a teardown loses at most one cell. Re-running skips cells already
present in the output, so it is restartable. Intended to be launched with
nohup and left alone for hours.

Usage:
    python3 research/screen.py --replicas 1000 --out ~/out/screen_v2.jsonl
    python3 research/screen.py --replicas 50 --features vol,fromlow   # smoke
"""

import argparse
import json
import multiprocessing as mp
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research import backtest as bt  # noqa: E402
from research import features as ft  # noqa: E402
from research import nullrun  # noqa: E402

LOOKBACKS = (10, 21, 63)
SIGNALS = ("raw", "sector")
HOLD = 10
POSITIONS = 20

_SHARED: dict = {}


def _init(shared: dict) -> None:
    global _SHARED
    _SHARED = shared


def cell_id(feature: str, lookback: int, reverse: bool, signal: str) -> str:
    return f"{feature}|{lookback}|{'top' if reverse else 'bottom'}|{signal}"


def _work(task):
    """One backtest: the real cell when seed is None, else a null replica."""
    feature, lookback, reverse, signal, seed = task
    s = _SHARED
    spec = bt.Spec(lookback=lookback, hold=HOLD, positions=POSITIONS,
                   signal=signal, reverse=reverse)
    result = bt.run(
        s["closes"], s["days"], spec, s["allocation"], s["per_share"],
        s["minimum"], sector_of=s["sector_of"], returns={}, universe=None,
        volumes=s["volumes"], lows=s["lows"],
        picker=None if seed is None else nullrun._random_picker(seed),
        scorer=ft.FEATURES[feature],
    )
    return seed, nullrun.metrics(result, HOLD, s["allocation"])


def sidak(k: int, alpha: float = 0.05) -> float:
    """Per-cell significance needed for family-wise `alpha` over k cells."""
    return 1.0 - (1.0 - alpha) ** (1.0 / k)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--replicas", type=int, default=1000)
    p.add_argument("--workers", type=int, default=0)
    p.add_argument("--features", default="", help="comma list; default all")
    p.add_argument("--lookbacks", default=",".join(str(x) for x in LOOKBACKS))
    p.add_argument("--start", default="2019-03-01")
    p.add_argument("--end", default="2026-07-10")
    p.add_argument("--allocation", type=float, default=100_000.0)
    p.add_argument("--out", required=True)
    args = p.parse_args()

    workers = args.workers or os.cpu_count() or 1
    names = [f for f in (args.features.split(",") if args.features else ft.FEATURES)
             if f in ft.FEATURES]
    lookbacks = [int(x) for x in args.lookbacks.split(",")]
    cells = [(f, lb, rev, sig)
             for f in names for lb in lookbacks
             for rev in (False, True) for sig in SIGNALS]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out_path.exists():
        for line in out_path.read_text().splitlines():
            try:
                done.add(json.loads(line)["cell"])
            except Exception:
                pass
        print(f"  resuming: {len(done)} cell(s) already in {out_path}")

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
    print(f"  sectors: {len(sector_of)} of {len(closes)} labelled")

    k = len(cells)
    bar = sidak(k)
    print(f"  {k} cells x {args.replicas} replicas = "
          f"{k * (args.replicas + 1):,} backtests on {workers} worker(s)")
    print(f"  family-wise 0.05 over {k} cells needs per-cell p <= {bar:.5f} "
          f"(Sidak); a {args.replicas}-replica null resolves "
          f"{1 / args.replicas:.5f}")

    shared = {
        "closes": closes, "volumes": volumes, "lows": lows, "days": days,
        "allocation": args.allocation, "per_share": bt.FIXED_PER_SHARE,
        "minimum": bt.FIXED_MIN, "sector_of": sector_of,
    }

    ctx = mp.get_context("fork")
    started = time.time()
    with ctx.Pool(workers, initializer=_init, initargs=(shared,)) as pool, \
            out_path.open("a") as sink:
        for n, (feature, lookback, reverse, signal) in enumerate(cells, 1):
            cid = cell_id(feature, lookback, reverse, signal)
            if cid in done:
                continue
            tasks = [(feature, lookback, reverse, signal, None)] + [
                (feature, lookback, reverse, signal, seed)
                for seed in range(args.replicas)
            ]
            real = None
            nulls = []
            for seed, m in pool.imap_unordered(_work, tasks, chunksize=4):
                if m is None:
                    continue
                if seed is None:
                    real = m
                else:
                    nulls.append(m)
            if real is None or not nulls:
                row = {"cell": cid, "status": "no periods"}
            else:
                alphas = [m["alpha"] for m in nulls]
                better = sum(1 for a in alphas if a >= real["alpha"])
                row = {
                    "cell": cid, "feature": feature, "lookback": lookback,
                    "tail": "top" if reverse else "bottom", "signal": signal,
                    "corpus": str(bt.CORPUS), "window": [days[0], days[-1]],
                    "strategy": real,
                    "null_alpha": nullrun.summarise(alphas),
                    "random_at_least_as_good": better,
                    "p_value_one_sided": better / len(alphas),
                    "replicas": len(alphas),
                    "sidak_bar": bar,
                }
            sink.write(json.dumps(row) + "\n")
            sink.flush()
            rate = n / max(time.time() - started, 1e-9)
            left = (len(cells) - n) / max(rate, 1e-9)
            flag = ""
            if row.get("p_value_one_sided") is not None:
                flag = "  <<< CLEARS THE BAR" if row["p_value_one_sided"] <= bar else ""
            print(f"  [{n:>3}/{k}] {cid:<34} "
                  f"alpha {row.get('strategy', {}).get('alpha', float('nan')):+7.2f}%  "
                  f"p {row.get('p_value_one_sided', float('nan')):.4f}"
                  f"  eta {left / 3600:.1f}h{flag}", flush=True)

    print(f"  done in {(time.time() - started) / 3600:.2f}h -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
