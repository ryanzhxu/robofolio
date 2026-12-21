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

`supervisor_outcome`/`supervisor_fails` exist because the signal box's
digest was the only place its hourly supervisor verdict ever reached a
human, and removing that digest (in favour of this one collector's single
mail) removed that place entirely. The supervisor's own log is
box-local -- `~/robofolio/supervise.log`, not the database this script
otherwise reads -- so this is the one field here that comes from a file
rather than a query.
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import calendar, killswitch  # noqa: E402
from runner.config import Config, load_config  # noqa: E402

# The hourly supervisor cron (runner/supervise.py) appends to this file on
# this same box; it is box-local in exactly the way the quant box's
# collector cannot see across ssh, which is the gap this module exists to
# close. Read, never written -- `summary` only ever reports this box's own
# log, the same box-local reach every other field here already has.
HOME = Path.home() / "robofolio"
SUPERVISOR_LOG = HOME / "supervise.log"

# Severity order for a day's worst supervisor outcome, mirroring
# runner.supervise._STATUS_ORDER. Kept as a local tuple rather than
# importing that private name: the two modules agree on the three
# outcome words by contract (runner/supervise.py:436 is what writes
# them), not by sharing an implementation detail.
_OUTCOME_ORDER = ("ok", "warn", "fail")


def _todays_supervisor_lines(log_path: Path, today: str) -> list[str]:
    """Every line `log_path` wrote for `today`, or `[]` if it can't be read.

    Shared by the outcome and check-name extraction below -- both need
    the same day-filtered slice of the log, so the degrade-to-empty
    behaviour (a missing file, an unreadable one, a decode error) lives
    here once rather than in each caller.

    `today` is matched as a substring of the stamp, the same way
    `daily_digest.todays_entries` matches its own log lines -- the ET
    stamp's date and this filter's `today` differ only in format, not
    in which day they mean, and market-hours entries have the UTC and
    Eastern dates agreeing besides.
    """
    try:
        lines = log_path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    return [line for line in lines if today in line]


def _finished_outcomes(lines: list[str]) -> list[str]:
    """Every "supervise finished" outcome among `lines`, oldest first.

    Reads only the one line each pass writes last -- "{stamp} supervise
    finished: {outcome} ({n} checks)" -- not the per-check [FAIL]/[WARN]
    lines `_nonok_check_names` reads below. A pass still mid-flight when
    the collector runs has no such line and so does not count as having
    run at all, the same reasoning `checks_section` already applies.
    """
    outcomes = []
    for line in lines:
        if "supervise finished:" not in line:
            continue
        tail = line.split("supervise finished:", 1)[1].strip()
        outcome = tail.split(" ", 1)[0] if tail else ""
        if outcome in _OUTCOME_ORDER:
            outcomes.append(outcome)
    return outcomes


def _nonok_check_names(lines: list[str]) -> list[str]:
    """Distinct check names with a [WARN] or [FAIL] line among `lines`,
    worst-first.

    `supervisor_outcome` already names the day's worst *severity* -- this
    names *which check*, because a bare "warn" cannot be told apart from
    another "warn". Measured on the live quant box's last 30 passes: 24
    were `warn` and 6 were `fail`, and the warn is not episodic --
    `check_drawdown` warns at half its limit and this book sits above
    half, so it warns on essentially every pass for the foreseeable
    future. Without the name, that standing drawdown warning is
    indistinguishable from `fill_sources` newly crossing its 25%
    limit-fallback threshold -- the exact silent cost drift the
    supervisor's own docstring says cost $31.75 on the first live day --
    and both would render as the same word, every day, which is the
    "trains the reader to stop looking" failure `checks_section`'s own
    docstring already warns about.

    Ordered fail-before-warn so that when `daily_digest.scoreboard_section`
    has to truncate this list to fit its column budget, the name it keeps
    is always the most serious one -- never whichever happened to sort
    first alphabetically or appear last in the log. Ties within a
    severity break by how many of today's passes hit that check, most
    first, then alphabetically for a stable order -- the same convention
    `checks_section` already uses for its own per-check ratios.
    """
    counts: dict[str, int] = {}
    fails: set[str] = set()
    for line in lines:
        if "[FAIL]" not in line and "[WARN]" not in line:
            continue
        # "<stamp> [FAIL] conids: 2 of 60 did not ..." -- the stamp
        # carries no "]" of its own, so the first one ends the tag.
        name = line.split("]", 1)[1].strip().partition(":")[0].strip()
        counts[name] = counts.get(name, 0) + 1
        if "[FAIL]" in line:
            fails.add(name)
    return sorted(counts, key=lambda n: (n not in fails, -counts[n], n))


def summary(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    supervisor_log: Path = SUPERVISOR_LOG,
    today: str | None = None,
) -> dict:
    """This arm's standing as a dict, ready to be JSON-encoded.

    `equity` and `uninvested` are passed through as the TEXT strings the
    schema stores them as (see runner/store.py's rationale for never using
    REAL), not converted to a number here.

    `run_date`/`status` and `equity`/`uninvested`/`positions`/`marked_on`
    are read from two separate queries because they can come from two
    different rows: the latest run describes what happened today, the
    last *marked* run describes the figures that are actually known.

    `supervisor_outcome`/`supervisor_fails` are the box's own supervisor
    standing for `today` -- the day's worst outcome across every pass that
    finished, and how many of those passes were not `ok`, out of how many
    ran. Aggregated over the whole day rather than sampled at the latest
    pass, for the same reason `daily_digest.checks_section` is: the conid
    check fails intermittently and heals before the day's last pass, so
    reading only the latest pass would print "ok" on a day that genuinely
    had a failure in it. Both are null when no pass has run today, which
    is this field's own "never ran" -- a box that has never run the
    supervisor must not read as a clean bill of health.

    `supervisor_checks` is which checks earned that outcome -- the
    distinct non-ok check names seen today, worst-first. `warn` alone
    does not say whether it is the account's standing drawdown warning
    or something new (`_nonok_check_names` above has the measured
    numbers); naming the check is what tells those apart. `[]` both when
    no pass has run today and when every pass that did was clean --
    `supervisor_outcome` is what tells those two apart.

    `supervisor_log` and `today` default to this box's real log and the
    real date so `main` needs no extra wiring; tests pass both explicitly
    to pin the aggregation without depending on the wall clock.
    """
    if today is None:
        today = calendar.now_et().date().isoformat()
    lines = _todays_supervisor_lines(supervisor_log, today)
    outcomes = _finished_outcomes(lines)
    if outcomes:
        supervisor_outcome = max(outcomes, key=_OUTCOME_ORDER.index)
        not_ok = sum(1 for o in outcomes if o != "ok")
        supervisor_fails = f"{not_ok}/{len(outcomes)}"
        # Gated on `outcomes`, not computed unconditionally: a pass still
        # mid-flight can have already written a [FAIL]/[WARN] line with
        # no "finished" verdict yet, which must not leak a check name
        # while `supervisor_outcome` is still null for that same reason.
        supervisor_checks = _nonok_check_names(lines)
    else:
        supervisor_outcome = None
        supervisor_fails = None
        supervisor_checks = []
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
        "supervisor_outcome": supervisor_outcome,
        "supervisor_fails": supervisor_fails,
        "supervisor_checks": supervisor_checks,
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
