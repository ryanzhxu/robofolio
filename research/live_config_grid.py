"""Is the LIVE quant config a plateau or a knife's edge?

Every robustness check this project has run so far tested *features* --
does illiquidity, volatility, momentum carry information. Nobody has ever
asked the same question about the live book's own configuration
(`runner/config.py`): `quant_lookback=5`, `quant_hold_days=10`,
`quant_stop=0.15`. This sweeps a grid around those three values, against
the same random-selection null `research/nullrun.py` already validated,
on the same three corpus vintages the feature screen used.

The question is not "is there alpha" -- `research/nullrun.py` already
showed the live selection rule (plain lookback return, sector-neutral) is
indistinguishable from a hat draw. The question is narrower: **given that
rule, did 5/10/0.15 happen to be chosen well relative to its neighbours,
or would 4/10/0.10 or 7/15/0.20 have looked just as reasonable at the time
it was picked?** A knife's edge is itself a red flag -- it means the
historical number that justified the choice was luck, not a property of
the strategy.

Fixed throughout: `signal="sector"`, `positions=20`, `scorer=None` (the
plain lookback return -- what the live book actually ranks on; none of
`features.py`'s 12 candidates, because that question was already answered
by the screen).

Costs, eligibility filters and the null methodology are unchanged from
`research/screen.py` and `research/nullrun.py` -- this only varies which
three numbers go into `Spec`.

Usage:
    python3 research/live_config_grid.py --replicas 1000 --out ~/out/grid_v2.jsonl
    python3 research/live_config_grid.py --replicas 50 --lookbacks 5 --holds 10 --stops 0.15  # smoke
"""

import argparse
import json
import multiprocessing as mp
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research import backtest as bt  # noqa: E402
from research import nullrun  # noqa: E402
from research.screen import sidak  # noqa: E402

LOOKBACKS = (3, 5, 7, 10)
HOLDS = (5, 10, 15, 21)
STOPS = (0.0, 0.10, 0.15, 0.20, 0.25)
POSITIONS = 20
SIGNAL = "sector"

_SHARED: dict = {}


def _init(shared: dict) -> None:
    global _SHARED
    _SHARED = shared


def cell_id(lookback: int, hold: int, stop: float) -> str:
    return f"lb{lookback}|hold{hold}|stop{stop:.2f}"


def _work(task):
    lookback, hold, stop, seed = task
    s = _SHARED
    spec = bt.Spec(lookback=lookback, hold=hold, positions=POSITIONS, signal=SIGNAL)
    result = bt.run(
        s["closes"], s["days"], spec, s["allocation"], s["per_share"],
        s["minimum"], sector_of=s["sector_of"], returns={}, universe=None,
        volumes=s["volumes"], lows=s["lows"], stop=stop, stop_fill="level",
        picker=None if seed is None else nullrun._random_picker(seed),
        scorer=None,
    )
    return seed, nullrun.metrics(result, hold, s["allocation"])


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--replicas", type=int, default=1000)
    p.add_argument("--workers", type=int, default=0)
    p.add_argument("--lookbacks", default=",".join(str(x) for x in LOOKBACKS))
    p.add_argument("--holds", default=",".join(str(x) for x in HOLDS))
    p.add_argument("--stops", default=",".join(str(x) for x in STOPS))
    p.add_argument("--start", default="2019-03-01")
    p.add_argument("--end", default="2026-07-10")
    p.add_argument("--allocation", type=float, default=100_000.0)
    p.add_argument("--out", required=True)
    args = p.parse_args()

    workers = args.workers or os.cpu_count() or 1
    lookbacks = [int(x) for x in args.lookbacks.split(",")]
    holds = [int(x) for x in args.holds.split(",")]
    stops = [float(x) for x in args.stops.split(",")]
    cells = [(lb, h, st) for lb in lookbacks for h in holds for st in stops]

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
    print(f"  {k} combos x {args.replicas} replicas = "
          f"{k * (args.replicas + 1):,} backtests on {workers} worker(s)")
    print(f"  live config is lookback={lookbacks[0] if 5 in lookbacks else 5} "
          f"hold={10 if 10 in holds else holds[0]} stop=0.15; "
          f"family-wise 0.05 over {k} combos needs per-cell p <= {bar:.5f}")

    shared = {
        "closes": closes, "volumes": volumes, "lows": lows, "days": days,
        "allocation": args.allocation, "per_share": bt.FIXED_PER_SHARE,
        "minimum": bt.FIXED_MIN, "sector_of": sector_of,
    }

    ctx = mp.get_context("fork")
    started = time.time()
    with ctx.Pool(workers, initializer=_init, initargs=(shared,)) as pool, \
            out_path.open("a") as sink:
        for n, (lookback, hold, stop) in enumerate(cells, 1):
            cid = cell_id(lookback, hold, stop)
            if cid in done:
                continue
            tasks = [(lookback, hold, stop, None)] + [
                (lookback, hold, stop, seed) for seed in range(args.replicas)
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
                sharpes = [m["sharpe"] for m in nulls]
                better = sum(1 for a in alphas if a >= real["alpha"])
                row = {
                    "cell": cid, "lookback": lookback, "hold": hold, "stop": stop,
                    "corpus": str(bt.CORPUS), "window": [days[0], days[-1]],
                    "strategy": real,
                    "null_alpha": nullrun.summarise(alphas),
                    "null_sharpe": nullrun.summarise(sharpes),
                    "random_at_least_as_good": better,
                    "p_value_one_sided": better / len(alphas),
                    "replicas": len(alphas),
                    "sidak_bar": bar,
                }
            sink.write(json.dumps(row) + "\n")
            sink.flush()
            rate = n / max(time.time() - started, 1e-9)
            left = (len(cells) - n) / max(rate, 1e-9)
            print(f"  [{n:>3}/{k}] {cid:<22} "
                  f"alpha {row.get('strategy', {}).get('alpha', float('nan')):+7.2f}%  "
                  f"sharpe {row.get('strategy', {}).get('sharpe', float('nan')):+5.2f}  "
                  f"p {row.get('p_value_one_sided', float('nan')):.4f}"
                  f"  eta {left / 3600:.1f}h", flush=True)

    print(f"  done in {(time.time() - started) / 3600:.2f}h -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
