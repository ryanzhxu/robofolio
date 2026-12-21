"""One arm's own standing, as a single JSON object on stdout.

A later task collects one of these from every arm on every box and
renders them as rows in one email, replacing the one-digest-per-arm mail
this box currently sends. That collector only ever sees this process's
stdout, never its source -- so the entire contract of this script is that
one line of JSON is all that reaches it. A stray print (a warning, a
progress line, a library that logs to stdout) corrupts the parse on the
collecting side with no error here to point at it, which is why `main`
prints nothing else and `summary` itself never prints at all.

This runs *on* the arm's own box, with `~/.env.<arm>` sourced, rather than
being computed centrally, because the allocation it reports
(`cfg.allocation_usd`) exists only in that file -- nothing central has
ever had reason to know it.

`runs` is written in two halves (see runner/store.py): `log_run_mark`
records equity/high-water/uninvested/positions, `log_run_outcome` records
status/actions/detail, and they upsert into the same row independently.
A day that skips as a non-trading day gets the outcome half only, which
means "ran, but no equity recorded" is a real, frequent row shape and must
not be reported the same as "never ran at all" -- the first still has a
`run_date`, the second has no row.

`closed_dates` counts distinct dates on which this arm closed at least one
position, not the number of closed positions. For an arm that closes a
cohort together that approximates a holding period; for one that closes
positions on staggered dates it does not, and counting positions instead
would overstate it either way -- hence the name.

On a market holiday the latest `runs` row is the outcome-only half: a
status and no mark. Reporting that row's (null) equity as this arm's
figure would make every arm read as STALE in the consuming task's email
on every holiday, which is false and -- cried often enough -- is the kind
of alarm that trains the reader to stop looking. So `equity`,
`uninvested`, and `positions` come from the most recent row that actually
carries a mark (equity is not null), not necessarily the latest row, and
`marked_on` -- that row's `run_date` -- says which day they describe.
`run_date` and `status` are unaffected: they still describe the latest
run, whatever it did. `marked_on` is a key rather than a silent
fall-back on purpose: showing an earlier day's figure without saying so
is the failure this whole email exists to avoid. A book with no marked
row at all (never ran, or marked only with a null equity) reports
`marked_on: null` right alongside `equity: null`, so "no figure" and "an
old figure" never look alike.

Opens its own connection read-only (`mode=ro`), the same URI form
`store.peer_positions` already uses to read a box-mate's book, because
this script must never be the thing that writes to an arm's database.
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import killswitch  # noqa: E402
from runner.config import Config, load_config  # noqa: E402


def summary(conn: sqlite3.Connection, cfg: Config) -> dict:
    """This arm's standing as a dict, ready to be JSON-encoded.

    `equity` and `uninvested` are passed through as the TEXT strings the
    schema stores them as (see runner/store.py's rationale for never using
    REAL), not converted to a number here.

    `run_date`/`status` and `equity`/`uninvested`/`positions`/`marked_on`
    are read from two separate queries because they can come from two
    different rows: the latest run describes what happened today, the
    last *marked* run describes the figures that are actually known.
    """
    latest = conn.execute(
        "SELECT run_date, status FROM runs ORDER BY run_date DESC LIMIT 1"
    ).fetchone()
    run_date, status = latest or (None, None)

    marked = conn.execute(
        "SELECT run_date, equity, uninvested, positions FROM runs"
        " WHERE equity IS NOT NULL ORDER BY run_date DESC LIMIT 1"
    ).fetchone()
    marked_on, equity, uninvested, positions = marked or (None, None, None, None)

    closed_dates = conn.execute(
        "SELECT COUNT(DISTINCT run_date) FROM fills"
        " WHERE side = 'SELL' AND realized_pnl IS NOT NULL"
    ).fetchone()[0]

    return {
        "book": cfg.book,
        "allocation": str(cfg.allocation_usd),
        "equity": equity,
        "uninvested": uninvested,
        "positions": positions,
        "run_date": run_date,
        "status": status,
        "halted": killswitch.is_halted(conn),
        "closed_dates": closed_dates,
        "marked_on": marked_on,
    }


def main() -> int:
    cfg = load_config(os.environ)
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    try:
        print(json.dumps(summary(conn, cfg)))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
