"""Is the strategy's alpha distinguishable from picking at random?

Every number this project has produced is reported without a null. "alpha
-4.48%" invites the question "compared with what?" and the honest answer
so far has been "compared with owning the whole eligible universe", which
is a *different* question from "compared with picking 20 of them at
random". A passive benchmark and a random-selection benchmark differ by
the size-and-concentration effect of holding 20 names instead of 3,250,
and that difference has never been measured here.

So: draw N random portfolios from exactly the eligible set the strategy
chose from, each period, under the identical cost model, sizing, schedule
and period bookkeeping. `backtest.run`'s `picker` seam makes this reuse
the production code path rather than a parallel reimplementation -- the
only thing that differs is which rows come out of `ranked`.

## Why this is the first thing run on the big box

**It has a known expected answer.** A random long-only basket drawn from
the universe should land near zero alpha against that universe, because
it *is* the universe, sampled. If this harness reports random portfolios
beating the market by 5%/yr, the harness is broken -- and discovering
that here is much cheaper than discovering it inside a measurement whose
answer nobody knows.

## Why fork, and why it matters everywhere

Measured on this corpus: a full `backtest.py` invocation takes 100.3 s of
which `load()` is **97.3 s**. Parsing 4,573 CSVs dominates; the
simulation is ~3 s. Every grid run in this project's history has paid
that 97 s per cell by spawning a process per cell.

Loading once in the parent and forking workers makes the corpus shared
copy-on-write, so marginal cost per replica is the ~3 s of simulation.
On 16 vCPU that is ~19,000 replicas/hour against ~36/hour.

Usage:
    python3 research/nullrun.py --replicas 2000 --workers 16
    python3 research/nullrun.py --replicas 200 --signal raw --out ~/out/null_raw.json
"""

import argparse
import json
import multiprocessing as mp
import os
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research import backtest as bt  # noqa: E402

# Set once in the parent, inherited by forked children through COW.
_SHARED: dict = {}


def metrics(result, hold: float, allocation: float) -> dict | None:
    """The numbers `report` prints, without printing them.

    Deliberately reuses `bt.annualise` and `bt.compounded` rather than
    recomputing: a null measured with a different annualisation than the
    thing it is the null *for* compares nothing.
    """
    strat = [net for _d, net, _b in result.periods]
    bench = [b for _d, _n, b in result.periods]
    if not strat:
        return None
    net = bt.annualise(strat, hold)
    mkt = bt.annualise(bench, hold)
    sd = statistics.pstdev(strat) if len(strat) > 1 else 0.0
    return {
        "periods": len(strat),
        "net_per_year": net,
        "passive_per_year": mkt,
        "alpha": net - mkt,
        "sharpe": (statistics.fmean(strat) / sd * (252 / hold) ** 0.5) if sd else 0.0,
        "edge_pp": bt.compounded(strat) - bt.compounded(bench),
        "win_rate": sum(1 for r in strat if r > 0) / len(strat) * 100,
    }


def _random_picker(seed: int):
    """A picker that ignores the ranking entirely.

    Seeded per replica so a surprising draw can be reproduced exactly --
    the whole point is to be able to go back and look at one.
    """
    rng = random.Random(seed)

    def pick(ranked, positions):
        return rng.sample(ranked, positions)

    return pick


def _one(seed: int) -> dict | None:
    s = _SHARED
    result = bt.run(
        s["closes"], s["days"], s["spec"], s["allocation"], s["per_share"],
        s["minimum"], sector_of=s["sector_of"], returns=s["returns"],
        universe=s["universe"], volumes=s["volumes"], lows=s["lows"],
        stop=s["stop"], stop_fill=s["stop_fill"],
        picker=_random_picker(seed),
    )
    m = metrics(result, s["spec"].hold, s["allocation"])
    if m is not None:
        m["seed"] = seed
    return m


def _init(shared: dict) -> None:
    global _SHARED
    _SHARED = shared


def summarise(alphas: list[float]) -> dict:
    alphas = sorted(alphas)
    n = len(alphas)
    def pct(p):
        if n == 1:
            return alphas[0]
        k = (n - 1) * p
        lo, hi = int(k), min(int(k) + 1, n - 1)
        return alphas[lo] + (alphas[hi] - alphas[lo]) * (k - lo)
    return {
        "n": n,
        "mean": statistics.fmean(alphas),
        "stdev": statistics.pstdev(alphas) if n > 1 else 0.0,
        "min": alphas[0], "max": alphas[-1],
        "p1": pct(0.01), "p5": pct(0.05), "p25": pct(0.25),
        "median": pct(0.50),
        "p75": pct(0.75), "p95": pct(0.95), "p99": pct(0.99),
    }


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--replicas", type=int, default=500)
    p.add_argument("--workers", type=int, default=0, help="0 = os.cpu_count()")
    p.add_argument("--signal", default="sector", choices=bt.SIGNALS)
    p.add_argument("--lookback", type=int, default=5)
    p.add_argument("--hold", type=int, default=10)
    p.add_argument("--positions", type=int, default=20)
    p.add_argument("--allocation", type=float, default=100_000.0)
    p.add_argument("--start", default="")
    p.add_argument("--end", default="")
    p.add_argument("--stop", type=float, default=0.0)
    p.add_argument("--stop-fill", default="level", choices=("level", "low"))
    p.add_argument("--out", default="")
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
    print(f"  load {time.time() - t0:.1f}s, {len(closes)} symbols, "
          f"{len(days)} sessions {days[0]} -> {days[-1]}")

    spec = bt.Spec(lookback=args.lookback, hold=args.hold,
                   positions=args.positions, signal=args.signal)
    sector_of: dict[str, str] = {}
    if args.signal == "sector":
        labels = bt.sectors.load()
        if not labels:
            print("  no sector cache; run research/sectors.py first", file=sys.stderr)
            return 1
        sector_of = {s: g for s, g in labels.items() if s in closes}
        print(f"  sectors: {len(sector_of)} of {len(closes)} labelled")
    returns: dict = {}
    universe = None
    if args.signal == "beta":
        returns, universe = bt.daily_returns(closes, days)

    shared = {
        "closes": closes, "volumes": volumes, "lows": lows, "days": days,
        "spec": spec, "allocation": args.allocation, "per_share": bt.FIXED_PER_SHARE,
        "minimum": bt.FIXED_MIN, "sector_of": sector_of, "returns": returns,
        "universe": universe, "stop": args.stop, "stop_fill": args.stop_fill,
    }

    # The strategy itself, same data, same window, for comparison.
    real = metrics(
        bt.run(closes, days, spec, args.allocation, bt.FIXED_PER_SHARE, bt.FIXED_MIN,
               sector_of=sector_of, returns=returns, universe=universe,
               volumes=volumes, lows=lows, stop=args.stop,
               stop_fill=args.stop_fill),
        spec.hold, args.allocation)
    print(f"  STRATEGY: alpha {real['alpha']:+.2f}%  sharpe {real['sharpe']:.2f}  "
          f"edge {real['edge_pp']:+.1f}pp  over {real['periods']} periods")

    print(f"  drawing {args.replicas} random portfolios on {workers} worker(s)...")
    t1 = time.time()
    ctx = mp.get_context("fork")          # fork, so the corpus is shared COW
    with ctx.Pool(workers, initializer=_init, initargs=(shared,)) as pool:
        got = [m for m in pool.imap_unordered(_one, range(args.replicas), chunksize=4)
               if m is not None]
    elapsed = time.time() - t1
    print(f"  {len(got)} replicas in {elapsed:.0f}s "
          f"({len(got)/max(elapsed,1e-9):.1f}/s)")

    alphas = [m["alpha"] for m in got]
    summary = summarise(alphas)
    better = sum(1 for a in alphas if a >= real["alpha"])
    out = {
        "corpus": str(bt.CORPUS),
        "window": [days[0], days[-1]],
        "spec": spec._asdict(),
        "stop": args.stop, "stop_fill": args.stop_fill,
        "strategy": real,
        "null_alpha": summary,
        "null_sharpe": summarise([m["sharpe"] for m in got]),
        "null_edge_pp": summarise([m["edge_pp"] for m in got]),
        "random_at_least_as_good": better,
        "p_value_one_sided": better / len(alphas) if alphas else None,
        "replicas": len(alphas),
        "seconds": elapsed,
    }
    print(f"  NULL alpha: mean {summary['mean']:+.2f}%  sd {summary['stdev']:.2f}  "
          f"p5 {summary['p5']:+.2f}%  p95 {summary['p95']:+.2f}%")
    print(f"  random draws at least as good as the strategy: "
          f"{better} of {len(alphas)}  (p = {out['p_value_one_sided']:.4f})")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(out, indent=1) + "\n")
        print(f"  wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
