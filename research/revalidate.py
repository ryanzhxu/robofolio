"""Re-validate a configuration across corpus vintages.

## The question this answers

Not "did the strategy drift?" but "does this result survive a different
draw of the data?" Those are different questions and only the second one
was ever unasked.

Measured 2026-12-04 on the configuration trading live:

    v1, its own window (from 2018-03)   alpha  +0.06%
    v1, windowed to 2019-02             alpha  -5.98%
    v2, same window                     alpha -12.14%

-6.04 pp from the date window, -6.16 pp from the vintage. That +0.06% is
the "approximately flat in both halves" recorded in HANDOFF as the
reason this cell was chosen over ones that swung ten points. It survives
neither perturbation.

The split-sample test missed it because **both of its halves came from
one vintage**. Splitting by date varies the period; it does not vary the
sample. A corpus is re-drawn from currently-listed names each time it is
built, so two vintages are two different universes over mostly the same
dates -- and that difference moved alpha by as much as the date window
did.

## Why not nightly

The strategy holds 10 periods, so a year yields ~25 independent
observations and a single day yields 0.04 of one. There is nothing to
learn nightly. Worse, getting new days requires a refetch, a refetch
restates history, and a restatement is a new vintage -- so a nightly
re-validation would generate a fresh 6 pp of vintage noise every night
and report it as drift.

Run this when a new vintage exists, which is a deliberate act, not on a
clock.

## Why the window is forced

Comparing vintages without pinning `--start`/`--end` measures the window
rather than the vintage: v1's common-session range begins 2018-03-14 and
v2's begins 2019-02-21 for the same `--end`, because newer listings move
the dates on which most of the universe trades. `verdict` refuses rows
whose windows or period counts disagree rather than averaging them into
a number that means nothing.

## What it does not do

It does not change a parameter, write a config, or touch the trading
path. It prints a table and a verdict and exits non-zero when the
verdict is not "stable". Acting on that is Option C, and the gates it
would need are described in
`docs/superpowers/specs/2026-12-04-continuous-improvement-design.md`.
"""

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BACKTEST = Path(__file__).resolve().parent / "backtest.py"

# Two same-sign results this far apart are not an estimate of one
# quantity. Chosen to be wider than the 6.16 pp vintage effect measured
# on 2026-12-04 would be if it were the whole story -- so a repeat of
# that case is flagged rather than normalised.
SPREAD_LIMIT_PP = 5.0


@dataclass(frozen=True)
class Verdict:
    status: str  # stable-positive | positive | negative | unstable | incomparable | insufficient
    detail: str
    spread: float = 0.0


def fixed_only(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Just the fixed-commission rows.

    Every run emits both commission schedules. Comparing a mixture
    across vintages would vary two things at once.
    """
    return [r for r in rows if r.get("schedule") == "fixed"]


def parse(output: str) -> list[dict[str, Any]]:
    """The JSON rows from a backtest run's output.

    Raises rather than returning empty when the marker is absent: an
    empty list reads as "the backtest found nothing", which is a much
    quieter failure than "the backtest did not run".
    """
    for line in output.splitlines():
        if line.startswith("JSON "):
            return json.loads(line[len("JSON "):])
    raise ValueError("no JSON line in backtest output; did the run fail?")


def verdict(rows: list[dict[str, Any]]) -> Verdict:
    """Whether a configuration survives being re-drawn.

    Order matters. Comparability is checked before anything is compared,
    because the failure this exists to catch looked like a result until
    the windows were lined up.
    """
    if len(rows) < 2:
        return Verdict(
            "insufficient",
            f"{len(rows)} vintage(s); a single draw is the situation that hid "
            "this problem for three weeks",
        )

    windows = {(r.get("first"), r.get("last")) for r in rows}
    if len(windows) > 1:
        return Verdict(
            "incomparable",
            f"vintages span different windows {sorted(windows)}; pin --start/--end, "
            "or the comparison measures the window rather than the vintage",
        )
    periods = {r.get("periods") for r in rows}
    if len(periods) > 1:
        return Verdict(
            "incomparable",
            f"same window but different period counts {sorted(periods)}; "
            "the samples are not the same sample",
        )

    alphas = [float(r["alpha"]) for r in rows]
    spread = max(alphas) - min(alphas)
    detail = (
        f"{len(alphas)} vintages, alpha "
        + ", ".join(f"{a:+.2f}%" for a in alphas)
        + f", spread {spread:.2f} pp"
    )
    if min(alphas) < 0 < max(alphas):
        return Verdict("unstable", detail + " -- sign flips between draws", spread)

    # Deliberately asymmetric: the bar for *accepting* a result is higher
    # than for rejecting one. If every draw is negative the conclusion is
    # actionable however wide the spread, because you do not need a
    # precise estimate of how bad something is to decline it. A positive
    # result has to be reproducible to be worth anything, and this
    # project has already produced three false positives from reading a
    # single number.
    if max(alphas) < 0:
        return Verdict("negative", detail, spread)
    if spread > SPREAD_LIMIT_PP:
        return Verdict("unstable", detail + f" -- spread exceeds {SPREAD_LIMIT_PP} pp", spread)
    return Verdict("positive", detail, spread)


def run_one(corpus: Path, args: argparse.Namespace) -> list[dict[str, Any]]:
    """One backtest against one vintage, windowed identically."""
    environment = dict(os.environ, ROBOFOLIO_CORPUS_DIR=str(corpus))
    command = [
        sys.executable, str(BACKTEST),
        "--signal", args.signal,
        "--lookback", str(args.lookback),
        "--hold", str(args.hold),
        "--positions", str(args.positions),
        "--start", args.start,
        "--end", args.end,
        "--json",
    ]
    completed = subprocess.run(
        command, env=environment, capture_output=True, text=True, check=False
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"backtest failed for {corpus}: {completed.stderr.strip()[:400]}"
        )
    return fixed_only(parse(completed.stdout))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--corpus", action="append", required=True,
                        help="a corpus vintage directory; pass it more than once")
    parser.add_argument("--start", required=True,
                        help="forced on every vintage; without it the comparison "
                             "measures the date window rather than the data draw")
    parser.add_argument("--end", required=True)
    parser.add_argument("--signal", default="sector")
    parser.add_argument("--lookback", type=int, default=5)
    parser.add_argument("--hold", type=int, default=10)
    parser.add_argument("--positions", type=int, default=20)
    args = parser.parse_args(argv)

    print(f"re-validating lookback {args.lookback}d, hold {args.hold}d, "
          f"{args.positions} positions, signal {args.signal}")
    print(f"window {args.start} -> {args.end}, forced on every vintage")
    print()

    rows: list[dict[str, Any]] = []
    for corpus in args.corpus:
        path = Path(corpus).expanduser()
        print(f"  running {path} ...", flush=True)
        rows.extend(run_one(path, args))

    print()
    print(f"  {'vintage':<28}{'symbols':>9}{'periods':>9}{'net/yr':>9}"
          f"{'passive':>9}{'alpha':>9}{'edge pp':>10}")
    for r in rows:
        print(f"  {Path(r['corpus']).name:<28}{r['symbols']:>9}{r['periods']:>9}"
              f"{r['net_per_year']:>8.2f}%{r['passive_per_year']:>8.2f}%"
              f"{r['alpha']:>+8.2f}%{r['edge_pp']:>+10.1f}")

    outcome = verdict(rows)
    print()
    print(f"  VERDICT: {outcome.status.upper()} -- {outcome.detail}")
    if outcome.status in ("unstable", "incomparable", "insufficient"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
