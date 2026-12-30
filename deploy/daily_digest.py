"""One end-of-day email summarising everything that ran. Replaces per-job mail.

Eight emails a trading day is enough volume that they stop being read, and
an alert nobody reads is worse than no alert -- it looks like coverage
without being coverage. So the jobs now only write their logs, and this
collects the day's entries into a single message after the last one
finishes.

What this is NOT: the dead-man's switch. healthchecks.io still watches for
a run that never happened, which is the failure this cannot see -- a
digest that is not sent because the box is gone sends nothing, and silence
from a thing that only speaks on success is indistinguishable from health.
Two different jobs: healthchecks answers "did it run", this answers "what
did it do".

Reads today's entries from each log by date rather than by tracking file
offsets, which keeps it stateless and safe to re-run. For market-hours
entries the UTC and Eastern dates agree (the session is 14:30-21:00 UTC),
so one date string matches both the runner's Eastern stamps and the
probes' UTC ones.

The trade list is the one section that does not come from a log. It is read
from the broker, because the account is the only authoritative record of
what was actually executed -- the runner's log says what it *decided* and
what it *submitted*, which is a weaker claim, and it says nothing at all
about an order placed by a diagnostic or by hand. A broker that cannot be
reached is reported as unknown and never as a flat day: those two readings
must not look alike, or the mail quietly becomes reassuring exactly when
something is wrong.

## Why this is a summary and not the logs

The first version quoted the day's log lines verbatim. On 2026-11-19 that
was **945 lines** -- 523 of per-symbol decisions and 355 listing every
symbol the signals service failed to return -- and a mail that long is
not read, which makes it the same failure as the eight-emails-a-day it
replaced.

So the numbers now come from the sources that actually know them: the
book for cash and the high-water mark, the broker for positions and
executions, Finnhub for marks. The log is reduced to what only it can
say -- the run's verdict, how many names were considered, and which
things went wrong -- with errors grouped by kind and counted rather than
listed one per line.

Every section degrades to a stated "unknown" rather than raising, for the
same reason the trade list does: a digest that fails to send reports
nothing at all, which is worse than a digest with a gap in it.
"""

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deploy import arm_summary  # noqa: E402
from runner import broker, calendar, crypto, finnhub, noise, notify, runnoise, store  # noqa: E402
from runner.config import load_config  # noqa: E402

HOME = Path.home() / "robofolio"
SOURCES = [
    ("Daily runner", HOME / "runner.log"),
    ("Price probe", HOME / "price_probe.log"),
    ("Buy zone probe", HOME / "buy_zone_probe.log"),
    ("Latency probe", HOME / "latency_probe.log"),
    ("Order path test (one-shot)", HOME / "order_path_test.log"),
]

# Deliberately NOT in SOURCES, which renders one "ran Nx" line per entry.
# The supervisor runs hourly, so "ran 24x" is the least interesting thing
# about it -- the whole point of the module is the invariants a run cannot
# see, and what matters is the verdict. It gets a section of its own.
SUPERVISOR_LOG = HOME / "supervise.log"

EASTERN = ZoneInfo("America/New_York")


def todays_entries(path: Path, date_stamp: str) -> list[str]:
    """Lines from `path` belonging to `date_stamp`, keeping probe blocks whole.

    A probe writes a dated header followed by indented detail, so a line is
    kept when it carries today's date *or* when it belongs to a block whose
    header did. The runner writes one dated line at a time and needs no
    such handling.
    """
    if not path.exists():
        return []
    kept: list[str] = []
    in_todays_block = False
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("==="):
            in_todays_block = date_stamp in line
            if in_todays_block:
                kept.append(line)
        elif in_todays_block or date_stamp in line:
            kept.append(line)
    return kept


def et_clock(trade_time: str) -> str:
    """The gateway's UTC "YYYYMMDD-HH:MM:SS" as an Eastern clock time.

    Fills are easiest to read against the session you watched, and the
    gateway reports UTC. An unparseable stamp is passed through untouched
    rather than guessed at.
    """
    try:
        stamp = datetime.strptime(trade_time, "%Y%m%d-%H:%M:%S")
    except ValueError:
        return trade_time
    return f"{stamp.replace(tzinfo=timezone.utc).astimezone(EASTERN):%H:%M:%S} ET"


def _carries_a_date(trade_time: str) -> bool:
    """True if `trade_time` opens with something that could be a YYYYMMDD."""
    return len(trade_time) >= 8 and trade_time[:8].isdigit()


def todays_trades(rows: list[broker.Trade], date_stamp: str) -> list[broker.Trade]:
    """`rows` filtered to `date_stamp`, which the gateway stamps as UTC.

    The endpoint answers with roughly a week of history, so without this
    filter every digest would re-report the same fills until they aged out.

    A row is only excluded on a date that is *present and different*. One
    with no readable date is kept, whatever else it contains: silently
    under-reporting a fill that really happened is the worse error, and the
    line shows its raw stamp so the reader can see why it is there.
    """
    compact = date_stamp.replace("-", "")
    return [
        t for t in rows if not _carries_a_date(t.time) or t.time.startswith(compact)
    ]


def _number(value, places: str = "2") -> str:
    """A trade figure for display, or "?" when the broker did not give one.

    An integral quantity is rendered without a fractional part. Decimal
    keeps its coefficient, so Decimal("6.0") formats as "6.0" under :g --
    correct of Decimal, wrong for a share count.
    """
    if value is None:
        return "?"
    if places != "2":
        if value == value.to_integral_value():
            return f"{int(value):,}"
        return f"{value:,g}"
    return f"{value:,.{places}f}"


def format_trade(t: broker.Trade) -> str:
    """One trade, narrow enough to read on a phone without wrapping.

    The order ref is dropped from this line and the venue with it, and
    the clock keeps only hours and minutes: all three are in the log, and
    a line that wraps on a narrow screen is harder to read than one that
    omits a detail nobody checks daily.

    Columns are sized for the values this account can actually produce --
    up to 9,999 shares and a 9,999.99 price, which is already far beyond
    a 10,000 allocation. A genuinely absurd row would exceed the budget,
    and in HTML each line is its own `white-space: pre` block, so it
    clips rather than wrapping the rest of the mail.
    """
    clock = et_clock(t.time).replace(" ET", "")[:5]
    return (
        f"  {clock:>5} {t.side:<4}{_number(t.quantity, 'g'):>5} "
        f"{t.symbol:<5}{_number(t.price):>8}"
    )


def trades_section(
    fetch: Callable[[], list[broker.Trade]], date_stamp: str
) -> tuple[list[str], int | None]:
    """(rendered section, count) for today's fills; count is None if unknown.

    `fetch` is injected so this is testable without a gateway, and its
    failure is caught here rather than allowed to kill the mail: a digest
    that does not send because the broker was down reports nothing at all,
    which is the one outcome worse than reporting a gap.
    """
    try:
        rows = todays_trades(fetch(), date_stamp)
    except Exception as exc:
        return [f"  (could not read trades from the broker: {exc})"], None
    if not rows:
        return ["  (none)"], 0
    rows = sorted(rows, key=lambda t: t.time)
    return [format_trade(t) for t in rows], len(rows)


def trade_count_suffix(count: int | None) -> str:
    """The subject-line phrase for `count`, keeping unknown distinct from zero."""
    if count is None:
        return "trades unknown"
    if count == 0:
        return "no trades"
    return f"{count} trade" if count == 1 else f"{count} trades"


def _missed_a_trading_day(marked_on: str, today: str) -> bool:
    """True if a trading day fell strictly between `marked_on` and `today`.

    This is the line between a holiday and a dead arm. `arm_summary`
    already carries the last real mark forward through a market holiday,
    naming the day it is from in `marked_on` -- so a gap that spans only
    weekend/holiday days is expected and must not alarm, or every holiday
    would train the reader to ignore the subject. A gap that spans a real
    trading day means the arm should have marked again and did not.

    Walked day by day rather than computed, because the gap this ever
    sees is small -- at most a long weekend plus one holiday -- and a
    calendar lookup per day is simpler to read than it would be to make
    exact.

    A mark dated today or later is returned on before any arithmetic
    happens. Nothing can have been missed strictly between two days that
    are not strictly apart, and the early return is also what keeps
    `date.max` -- which a peer can legitimately report, since
    `_plausible_arm` can only check that `marked_on` parses -- from
    raising `OverflowError` on the `+ timedelta(days=1)` below.
    """
    day = date.fromisoformat(marked_on)
    end = date.fromisoformat(today)
    if day >= end:
        return False
    day += timedelta(days=1)
    while day <= end:
        if calendar.is_trading_day(day):
            return True
        day += timedelta(days=1)
    return False


def _needs_attention(arm: dict, today: str) -> bool:
    """True if `arm`'s row is something other than an unremarkable day.

    Three cases collapse into one: unreachable (the ssh failed), never
    marked (no `marked_on` at all -- a book that has never once recorded
    a figure), and marked but behind a trading day it should have caught
    up to. All three are the same failure from the reader's point of
    view -- "this row cannot be trusted at face value" -- so the subject
    treats them alike even though the body explains which one it was.
    """
    if arm.get("unreachable"):
        return True
    marked_on = arm.get("marked_on")
    if marked_on is None:
        return True
    return _missed_a_trading_day(marked_on, today)


def arms_alarm(arms: Sequence[dict], today: str) -> str:
    """The subject-line phrase for arms needing a look, or "" if none do.

    The subject is the only part of this mail read every day -- a stale
    or unreachable arm has to show there, not only in the scoreboard
    below it, or an email that looks complete at a glance is exactly the
    failure this task exists to avoid. A collector that was never told
    about its peers is the same failure one step earlier: the arms it
    omitted cannot be stale rows because they are not rows at all, so it
    gets its own phrase rather than being folded into the count.
    """
    rows = [arm for arm in arms if not arm.get("peers_unconfigured")]
    parts = []
    if len(rows) != len(arms):
        parts.append("PEERS UNSET")
    stale = sum(1 for arm in rows if _needs_attention(arm, today))
    if stale:
        parts.append(f"{stale} ARM(S) STALE")
    # Separate from the stale count, not folded into it. A degraded run
    # still writes its mark, so "STALE" is the wrong word for it, and
    # the two send the reader to different evidence: a stale arm did not
    # report, a degraded one reported that its own run went wrong.
    # "skipped" is deliberately not here -- every arm reports it on
    # every non-trading day.
    degraded = sum(1 for arm in rows if arm.get("status") == "degraded")
    if degraded:
        parts.append(f"{degraded} ARM(S) DEGRADED")
    # Only "fail" counts, never "warn" -- measured, not assumed, so a
    # future reader does not "fix" this into counting warn too. On the
    # live quant box's last 30 passes, 24 came back warn and only 6
    # fail. That is not episodic: `check_drawdown` warns at half its
    # limit, and that book sits above half, so the warning is standing
    # for the foreseeable future, not tied to any one event like
    # check_auth's own (much rarer, 6-of-30) IBKR-maintenance warn.
    # Counting warn into this alarm would put a marker in the subject on
    # essentially every single day -- the cry-wolf failure a warn/fail
    # split exists to prevent in the first place.
    supervisor_failed = sum(1 for arm in rows if arm.get("supervisor_outcome") == "fail")
    if supervisor_failed:
        parts.append(f"{supervisor_failed} ARM(S) SUPERVISOR FAIL")
    return "".join(f"{part} \u00b7 " for part in parts)


# 32 columns at 15px. The previous attempt said 36 at 16px and still
# wrapped on an iPhone 13 Pro, because it budgeted for this layout's own
# padding and forgot that iOS Mail adds its own message insets of about
# 16px a side:
#
#   36 cols x 16px x 0.60 advance + 16 own + 32 Mail  = 394px
#   available on a 13 Pro                             = 390px
#
# Four pixels over, and a monospace line that does not fit wraps, which
# is worse than any amount of narrowness.
#
#   32 cols x 15px x 0.60 + 16 + 32 = 336px, inside 375px on the
#   narrowest standard phone, with room to spare.
#
# Measured, after 32 still wrapped: on an iPhone 13 Pro the only content
# lines that wrapped were the five portfolio rows, which were the only
# content at exactly 32. Sixteen lines of 31 rendered correctly, so the
# real ceiling on that device is 31, not the 32 the arithmetic allowed.
# The rules were 32 as well, but a wrapped row of dashes is nearly
# invisible, which is why the portfolio rows were what got reported.
#
# So the budget is 31 and the arithmetic is kept as the sanity check
# rather than the authority -- a glyph advance of 0.60 is a nominal
# figure, and the device is the thing that decides.
WIDTH = 31

# The portfolio rows get more room than the budget, not just enough.
# They were the lines that failed, and sitting a single column inside a
# limit that has already been wrong twice is not a margin.
PORTFOLIO_LABEL = 13
PORTFOLIO_VALUE = 13
# One column inside the budget: wide enough that content does not overhang
# a rule noticeably, narrow enough that a rule can never be the line that
# wraps. The portfolio rows are deliberately narrower still.
RULE_HEAVY = "  " + "=" * (WIDTH - 3)
RULE_LIGHT = "  " + "-" * (WIDTH - 3)

UP, DOWN, WARN = "\u25b2", "\u25bc", "\u25b2"


def heading(text: str, count=None, heavy: bool = False) -> list[str]:
    label = f"{text} ({count})" if count is not None else text
    return [f"  {label}", RULE_HEAVY if heavy else RULE_LIGHT]


def arrow_pct(pct) -> str:
    """A signed percentage as a direction and a magnitude.

    The arrow carries the sign so the number itself never needs a
    leading minus in a column, which is what made the old table hard to
    scan at a glance.
    """
    if pct is None:
        return "-"
    return f"{DOWN if pct < 0 else UP} {abs(pct):.2f}"


def _fmt(value, places: int = 2, width: int = 0) -> str:
    """A number for a column, or a dash when it is not known."""
    if value is None:
        return "-".rjust(width)
    return f"{value:,.{places}f}".rjust(width)


def _since_allocation(arm: dict) -> str:
    """`arm`'s equity against its own allocation, as a signed percentage.

    Against allocation, not a since-inception high-water mark, and that
    has to be said rather than assumed: the arms are funded differently,
    and a figure measured against the wrong base would read as a gain or
    loss that is not actually one.
    """
    equity, allocation = arm.get("equity"), arm.get("allocation")
    if equity is None or not allocation:
        return "-"
    pct = (Decimal(equity) / Decimal(allocation) - 1) * 100
    return arrow_pct(pct)


def scoreboard_section(arms: Sequence[dict], today: str) -> list[str]:
    """One row per arm: its book, its equity, and its move since allocation.

    Placed above the existing single-arm detail -- an email with four
    arms and the body of one is the "looks complete when an arm is
    missing" failure this task exists to avoid, so every arm gets a row
    here whether or not it answered.

    Deliberately terse: `positions` and `uninvested` already have a home
    in the detail section below for the one arm this box runs, and
    repeating all ten fields for every arm would blow the column budget
    before the figure that matters -- the equity -- is even on the line.

    `status` and `closed_dates` do not have that home, which is why both
    are rendered here. A non-`ok` status is the whole reason `status` is
    in the contract: a run that degraded at 10:00 still writes its mark,
    so without this line the evening row is indistinguishable from a
    healthy one -- and for a peer, whose runner log this box never
    reads, nothing else in the mail would ever say so. `closed_dates` is
    labelled "to date" because it counts distinct days with at least one
    realised exit over the arm's whole life, which is a different
    quantity from the detail section's `closed` (today's order count).

    `collect_arms`'s unconfigured marker is handled before the rows and
    excluded from the count: it says the list below may be incomplete,
    so it cannot be one of the things the list counts. Its wording is
    deliberately not "unreachable" -- a peer that was named and did not
    answer is a dead box, a peer that was never named is a setting
    missing from `~/.env.<arm>`, and the operator fixes those two on
    different machines.
    """
    rows = [arm for arm in arms if not arm.get("peers_unconfigured")]
    out = heading("ARMS", len(rows), heavy=True)
    if len(rows) != len(arms):
        out += [
            "  PEERS NOT CONFIGURED"[:WIDTH],
            "  no ROBOFOLIO_PEER_ARMS set:"[:WIDTH],
            "  arms may be missing below"[:WIDTH],
        ]
    out.append("  since % vs. own allocation"[:WIDTH])
    for arm in rows:
        label = (arm.get("book") or "?")[:8]
        if arm.get("unreachable"):
            out.append(f"  {label:<8} (unreachable)"[:WIDTH])
            continue
        equity = arm.get("equity")
        if equity is None:
            out.append(f"  {label:<8} (no data yet)"[:WIDTH])
        else:
            out.append((
                f"  {label:<8}{_fmt(Decimal(equity), 2, 11)} "
                f"{_since_allocation(arm)}%"
            )[:WIDTH])
            marked_on = arm.get("marked_on")
            if marked_on:
                # Unconditional, not just when the date differs from
                # `today`. The run that writes this mark finishes hours
                # before the digest sends, so even a same-day mark is
                # already stale against the live EQUITY figure printed
                # below -- hiding this line exactly on the days that gap
                # exists is what let the two numbers look like one.
                out.append(f"    mark {marked_on}"[:WIDTH])
        status = arm.get("status")
        if status and status != "ok":
            out.append(f"    run: {status}"[:WIDTH])
        # Peer's own supervisor state for the day -- the whole reason this
        # field was added to the contract. Its hourly conids/reconciliation
        # checks are box-local and this collector pulls no peer logs, so
        # without this line a peer's supervisor FAIL reached no mail at
        # all. Rendered on any non-ok outcome, same as `status` above;
        # only "fail" marks the subject (see `arms_alarm`), so a `warn`
        # earned only through IBKR's nightly maintenance window still
        # shows here without crying wolf there.
        #
        # A bare outcome word is named which checks earned it, not just
        # shown as a ratio: measured on the live quant box, `warn` is not
        # episodic -- `check_drawdown` warns at half its limit and that
        # book sits above half, so 24 of its last 30 passes warned for
        # that one reason alone. Without the name, that standing warning
        # is indistinguishable from `fill_sources` newly crossing its
        # own threshold -- the exact silent drift the supervisor exists
        # to catch -- and both would read as the same word every day,
        # training the reader to stop looking at this row at all.
        #
        # `supervisor_checks` already arrives worst-first (fail before
        # warn; see arm_summary._nonok_check_names), so the plain
        # `[:WIDTH]` slice below truncates the *least* serious name off
        # the end when both don't fit, never the most serious one off
        # the front. Falls back to the bare ratio when a peer has not
        # yet carried `supervisor_checks` at all, rather than that row
        # going silent.
        supervisor_outcome = arm.get("supervisor_outcome")
        if supervisor_outcome and supervisor_outcome != "ok":
            checks = arm.get("supervisor_checks")
            detail = " ".join(checks) if checks else (arm.get("supervisor_fails") or "?")
            out.append(f"    supervisor: {supervisor_outcome} {detail}"[:WIDTH])
        closed_dates = arm.get("closed_dates")
        if closed_dates is not None:
            out.append(f"    closed {closed_dates} day(s) to date"[:WIDTH])
        # Kept distinct from the `run:` line above: `status` is what one
        # run did, `halted` is the killswitch latched on this book until
        # a human clears it.
        if arm.get("halted"):
            out.append("    HALTED"[:WIDTH])
    return out


def portfolio_section(
    equity, cash, stock, high_water, total, unrealised, allocation, drawdown_limit, open_count
) -> list[str]:
    """Where the money is. The question the mail exists to answer first."""
    if equity is None or high_water is None or not high_water:
        return ["  EQUITY  (unavailable)", RULE_HEAVY]
    change = (equity / high_water - 1) * 100
    halt_at = -(drawdown_limit * 100)
    def row(label: str, value: str) -> str:
        return f"  {label:<{PORTFOLIO_LABEL}}{value:>{PORTFOLIO_VALUE}}"

    return [
        f"  EQUITY  {_fmt(equity)}".ljust(WIDTH - 8) + arrow_pct(change) + "%",
        # The scoreboard above states its own percentage is against
        # allocation; this one is against high-water, and the two
        # diverge every normal trading day (the scoreboard's mark is
        # written hours before this live figure). Naming the base here
        # is what keeps a reader from reading the two numbers as one.
        "  live, vs high-water mark",
        RULE_HEAVY,
        row("cash", _fmt(cash)),
        row("stock", _fmt(stock)),
        row("unrealised", _fmt(unrealised)),
        row("total P/L", _fmt(total)),
        row("headroom", f"{change - halt_at:+.2f} pts"),
    ]


def positions_section(rows) -> list[str]:
    """Open positions, then what each one needs to do to leave.

    Two narrow blocks rather than one eight-column table. The wide table
    wrapped on a phone, and a wrapped numeric column is worse than no
    column alignment at all.
    """
    if rows is None:
        return ["  (positions unavailable)"]
    if not rows:
        return ["  (none)"]
    out = [f"  {'sym':<5}{'entry':>8}{'now':>8}{'%':>8}"]
    for r in rows:
        out.append(
            f"  {r['symbol']:<5}{_fmt(r['entry'], 2, 8)}"
            f"{_fmt(r['now'], 2, 8)}{arrow_pct(r['pct']):>8}"
        )
    out += ["", f"  {'':<5}{'qty':>4}{'target':>10}{'stop':>10}"]
    for r in rows:
        out.append(
            f"  {r['symbol']:<5}{r['quantity']:>4}"
            f"{_fmt(r['target'], 2, 10)}{_fmt(r['stop'], 2, 10)}"
        )
    return out


def summarise_run(lines: list[str]) -> dict:
    """Run-level facts from the log, which is the only place they exist.

    Reads **both** books. They share an execution path and therefore the
    order lines, but not the lines above them: the signal book screens a
    universe and assesses each name, while the quant book ranks a
    cross-section and quotes a shortlist. `flavour` records which one
    wrote this log so `run_section` can show the rows that mean
    something and omit the ones that do not.

    The quant book was briefly invisible here. Its runner logged no
    "run finished" line, so a flawless run reported "no runner entry
    today" -- indistinguishable from a run that never fired, which is
    the one thing a daily digest exists to tell apart.
    """
    verdict = next(
        (l.split("run finished: ")[-1] for l in reversed(lines) if "run finished" in l),
        "no runner entry today",
    )
    # The runner says "ok, 4 action(s), 4 action(s) executed" -- the count
    # twice, and 37 characters against a 36-column budget. The headline
    # needs the status, not the repetition.
    verdict = verdict.replace(" action(s) executed", " executed")
    if verdict.count(", ") >= 2:
        head, _, tail = verdict.partition(", ")
        verdict = f"{head}, {tail.split(', ')[-1]}"
    screened = next(
        (l.split("screened ")[-1].split(" candidates")[0]
         for l in lines if "screened" in l and "candidates" in l),
        None,
    )
    ranked = next(
        (l.split("ranked ")[-1].split(" candidates")[0]
         for l in lines if "ranked " in l and "candidates" in l),
        None,
    )
    quoted = next(
        (l.split("quoted ")[-1].split(";")[0].strip()
         for l in lines if "quoted " in l),
        None,
    )
    # Orders, counted off the lines `_place_actions` writes -- which both
    # books share, because both go through it. `(ref ` is what makes
    # these order lines rather than decision lines: the signal book also
    # logs ": open N @ price -- screen rank ...", one per *considered*
    # name, and counting those reported 85 on a day it placed 9 orders.
    orders = [l for l in lines if "(ref " in l]
    return {
        "verdict": verdict,
        "flavour": "quant" if ranked and not screened else "signal",
        "screened": screened or ranked,
        "ranked": ranked,
        "quoted": quoted,
        "unreachable": sum(1 for l in lines if "entry signal unreachable" in l),
        "candidates": sum(1 for l in lines if "corrected" in l and "buy_now" in l),
        "opened": sum(1 for l in orders if " BUY " in l),
        "closed": sum(1 for l in orders if " SELL " in l),
        "fallbacks": sum(1 for l in lines if "no execution found" in l),
    }


def run_section(summary: dict, reconciled) -> list[str]:
    rec = {True: "yes", False: "NO - will halt", None: "unknown"}[reconciled]
    assessed = "-"
    if summary["screened"] and summary["screened"].isdigit():
        assessed = int(summary["screened"]) - summary["unreachable"]
    if summary.get("flavour") == "quant":
        # No screen, no per-name assessment, no near-support correction.
        # What matters instead is how much of the cross-section survived
        # the filters, and whether every shortlisted name got a quote --
        # a short count there means Finnhub rate-limited the run, which
        # silently drops candidates rather than raising.
        return [
            f"  ranked        {summary['ranked'] or '-'}",
            f"  quoted        {summary['quoted'] or '-'}",
            f"  opened        {summary['opened']}",
            f"  closed        {summary['closed']}",
            f"  reconciled    {rec}",
        ]
    return [
        f"  screened      {summary['screened'] or '-'}",
        f"  assessed      {assessed}",
        f"  unreachable   {summary['unreachable']}",
        f"  candidates    {summary['candidates']}",
        f"  opened        {summary['opened']}",
        f"  closed        {summary['closed']}",
        f"  reconciled    {rec}",
    ]


# Patterns worth surfacing, in the order a reader should care about them.
_PROBLEM_KINDS = (
    ("halt", "HALTED"),
    ("reconciliation failed", "book/broker mismatch"),
    ("not submitted", "order not submitted"),
    ("no execution found", "fill priced at limit"),
    ("could not apply fill", "fill not applied"),
    ("SIGNALS UNUSABLE", "signals unusable"),
    ("entry signal unreachable", "signals 5xx, skipped"),
    ("degraded", "run degraded"),
)


def problems_section(lines: list[str]) -> list[str]:
    """Errors grouped by kind and counted.

    Listing them one per line is what made the old mail unreadable: 72
    unreachable symbols is one problem repeated, not 72 problems.
    """
    found = []
    for needle, label in _PROBLEM_KINDS:
        hits = [l for l in lines if needle in l]
        if not hits:
            continue
        found.append(f"  {WARN} {len(hits):>3}x  {label}")
    return found or ["  (none)"]


def supervisor_passes(lines: list[str]) -> list[list[str]]:
    """Today's supervisor passes, split on their own "finished" lines.

    A partial pass at the tail -- the digest can run while one is in
    flight -- is dropped rather than reported, because a pass with no
    verdict line has no verdict.
    """
    passes: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        current.append(line)
        if "supervise finished" in line:
            passes.append(current)
            current = []
    return passes


def checks_section(lines: list[str]) -> tuple[list[str], int]:
    """What the supervisor found today, and how many checks failed.

    This exists because the supervisor was writing FAILs to a log nobody
    read. `deploy/robofolio-quant.cron` claimed "the digest surfaces" its
    exit code and that was untrue: it had been failing on contract
    resolution since it was installed on 2026-12-04 and nothing reported
    it. The digest is the only notification channel this project has that
    is known to deliver, so anything that needs to be seen comes here.

    **The day is aggregated, not sampled at the end.** Reporting the
    latest pass was the obvious design and it was wrong. Measured over the
    first 34 passes: 8 failed, and the *last* pass of each day was clean
    both days, so a latest-pass section would have reported "all ok" while
    hiding every one of them. The conid check fails intermittently because
    IBKR's secdef hit ordering is unstable -- EQR, MMC and BK each failed
    three passes and resolved correctly in others -- and an intermittent
    wrong-contract resolution is the dangerous case precisely because it
    heals before anyone looks.

    So each failing check is one line carrying how many of the day's
    passes it failed. The ratio is the information: 7/24 is an unstable
    lookup, 24/24 is something broken.

    Only failures and warnings are rendered. A list of seven OKs trains
    the reader to skip the section, and a skipped section is the state
    this change is fixing.

    Detail is wrapped rather than truncated. "2 of 60 did not resolve to a
    US stock: MMC, BK" is 48 columns against a budget of 31, and the part
    that would be cut -- the symbols -- is the only part that tells you
    where to look.
    """
    passes = supervisor_passes(lines)
    if not passes:
        return ["  (supervisor has not run)"], 0

    counts: dict[str, int] = {}
    fails: set[str] = set()
    latest: dict[str, str] = {}
    for block in passes:
        for line in block:
            if "[FAIL]" not in line and "[WARN]" not in line:
                continue
            # "<stamp> [FAIL] conids: 2 of 60 did not ..." -- the stamp
            # carries no "]" of its own, so the first one ends the tag.
            name, _, detail = line.split("]", 1)[1].strip().partition(":")
            name = name.strip()
            counts[name] = counts.get(name, 0) + 1
            latest[name] = detail.strip()
            if "[FAIL]" in line:
                fails.add(name)

    total = len(passes)
    if not counts:
        return [f"  all ok across {total} pass(es)"], 0

    out: list[str] = []
    for name in sorted(counts, key=lambda n: (-counts[n], n)):
        # "!" rather than the WARN arrow. The arrows carry a *direction*
        # and `tone_of` reads them that way -- it would have tinted a
        # failing check green, because WARN and UP are the same glyph and
        # only `problems_section`'s "Nx  " shape distinguishes them.
        out.append(f"  ! {name} {counts[name]}/{total}"[:WIDTH])
        out += [f"    {row}" for row in textwrap.wrap(latest[name], WIDTH - 4)]
    return out, len(fails)


def probe_line(title: str, path: Path, date_stamp: str) -> list[str]:
    """One line per probe, plus any headline worth reading daily.

    The probes' own output is 65-95 characters wide and the buy-zone probe
    lists hundreds of rows, so quoting any of it breaks the layout and
    reintroduces the wall of text this redesign removed. What belongs in
    the mail is that the probe ran; the detail belongs in its log.

    The exception is the buy-zone hit rate, which is a number being
    accumulated day over day to decide whether the quant strategy is worth
    building. A number nobody sees is not being accumulated.
    """
    lines = todays_entries(path, date_stamp)
    if not lines:
        return []
    runs = sum(1 for line in lines if line.startswith("===")) or 1
    out = [f"  {title[:14]:<15}ran {runs}x"]
    for line in lines:
        text = " ".join(line.split())
        if text.startswith("nearest support") and "/" in text and "+" not in text:
            # Only the fraction and the rate matter; the label is implied
            # by the probe it came from.
            numbers = text.replace("nearest support", "").strip()
            out.append(f"    near-sup {' '.join(numbers.split())}"[:WIDTH])
    return out


def latest_probe_block(path: Path, date_stamp: str) -> list[str]:
    """The last block from a probe log today, not every block.

    Four price probes a day is four near-identical tables; the last one is
    the one that describes the close.
    """
    lines = todays_entries(path, date_stamp)
    if not lines:
        return ["  (nothing logged today)"]
    starts = [i for i, l in enumerate(lines) if l.startswith("===")]
    block = lines[starts[-1]:] if starts else lines
    if block and block[0].startswith("==="):
        # The block's own header duplicates the section heading above it;
        # keep only the timestamp it carries.
        stamp = block[0].strip("= ").replace("price probe ", "").replace("buy zone probe ", "")
        block = [f"  at {stamp}"] + block[1:]
    if len(block) > 10:
        block = block[:10] + [f"  ... {len(block) - 10} more line(s)"]
    return block


# Colour, applied only to the HTML alternative. The plain part stays
# plain -- it is the authoritative copy and must read identically for
# anyone whose client refuses HTML.
#
# Chosen for legibility against the block's OWN background rather than the
# client's. Gmail ignores prefers-color-scheme, so a media query is not a
# reliable way to be dark-mode safe; carrying our own background is. The
# block therefore renders the same whatever theme the reader has, which is
# the practical meaning of "safe in dark mode" for mail.
BACKGROUND = "#f6f8fa"
FOREGROUND = "#1f2328"
TONES = {
    "gain": "#1a7f37",
    "loss": "#cf222e",
    "warn": "#9a6700",
    "head": "#1f2328",
    "rule": "#8c959f",
    "muted": "#656d76",
}


def tone_of(line: str) -> str | None:
    """Which tone a rendered line carries, if any.

    Classifies the finished text rather than threading a tone through
    every section, so the plain copy stays the single source of truth and
    the worst a misclassification can do is mis-tint a line.
    """
    stripped = line.strip()
    if not stripped:
        return None
    if set(stripped) <= {"=", "-"}:
        return "rule"
    if WARN in line and "x  " in line:
        return "warn"
    # A failing supervisor check. No other section emits a leading "!",
    # and it is tested before the arrows because a check has no direction.
    if stripped.startswith("! "):
        return "loss"
    if "NO - the next run will halt" in line:
        return "loss"
    if DOWN in line:
        return "loss"
    if UP in line:
        return "gain"
    if stripped.startswith("...") or stripped.startswith("("):
        return "muted"
    if stripped == stripped.upper() and any(c.isalpha() for c in stripped):
        return "head"
    return None


def to_html(lines: list[str], subject: str) -> str:
    """The same lines, in a monospace block, tinted and sized for a phone.

    Everything stays inside one <pre>: the layout is columnar, and
    reflowing it into table markup is how aligned numbers stop being
    aligned across mail clients.

    Four things here exist specifically for mobile, and each fixes a real
    iOS Mail behaviour:

    - a full document with a **viewport** declaration. Without one, iOS
      Mail shrink-to-fits the message, so a 45-column block arrives
      correctly laid out and unreadably small. This is the single change
      that mattered most.
    - **text-size-adjust: 100%**, because iOS otherwise inflates text it
      judges too small and breaks the column alignment it is inflating.
    - **color-scheme: light**, so iOS does not force-invert the block and
      fight the background it carries for contrast.
    - **one div per line, each `white-space: pre`**, rather than a single
      <pre> wrapping everything. Per-line is strictly more robust: a
      client that drops or rewrites the outer element still cannot wrap
      an individual row, and `pre` preserves the leading and internal
      spaces the columns are built from, which `nowrap` would collapse.

    Font size is 15px against a 32-column layout: 288px of glyphs inside
    375px less padding and Mail's own insets. See WIDTH for the arithmetic
    and for why the previous 16px/36-column pair overflowed by four
    pixels.
    """
    from html import escape

    out = []
    for line in lines:
        tone = tone_of(line)
        text = escape(line) or "&nbsp;"
        if tone:
            text = f'<span style="color:{TONES[tone]}">{text}</span>'
        out.append(text)
    rows = "\n".join(
        f'<div style="white-space:pre">{line}</div>' for line in out
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{escape(subject)}</title>
</head>
<body style="margin:0;padding:8px;background:{BACKGROUND};
 -webkit-text-size-adjust:100%;text-size-adjust:100%">
<div style="background:{BACKGROUND};color:{FOREGROUND};padding:10px 8px;
 border-radius:6px;max-width:460px;
 font:15px/1.38 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace">
{rows}
</div>
</body>
</html>
"""


def gather(cfg, date_stamp: str) -> dict:
    """Portfolio state from the book, the broker and Finnhub.

    Every lookup is individually guarded. A digest that raises sends
    nothing, and nothing is strictly worse than a gap -- the same rule the
    trade list already follows.
    """
    out = {
        "cash": None, "stock": None, "equity": None, "high_water": None,
        "total": None, "unrealised": None, "positions": None, "reconciled": None,
    }
    try:
        conn = sqlite3.connect(cfg.db_path)
        cash = conn.execute(
            "select value from state where key='uninvested'").fetchone()
        water = conn.execute(
            "select value from state where key='high_water_mark'").fetchone()
        out["cash"] = Decimal(cash[0]) if cash else None
        out["high_water"] = Decimal(water[0]) if water else None
        held = list(conn.execute(
            "select symbol,quantity,entry_price,invalidation_level from positions order by symbol"))
    except Exception:
        return out

    try:
        reported = broker.live_positions(cfg.gateway_base, cfg.account_id)
        # The broker reports one quantity per symbol for the whole
        # account, so the believed side is this arm's book plus every
        # box-mate arm's -- this arm alone against the account prints
        # "NO - will halt" every day on a healthy two-arm account, which
        # is the looks-broken-when-it-isn't failure in a costume.
        #
        # Inside the same guard as the broker read on purpose: an
        # unreadable peer book leaves `reconciled` as None, which renders
        # as "unknown". "We could not tell" and "the books disagree" must
        # not look alike, and the rest of the mail still has to send.
        believed = {s: q for s, q, _e, _i in held}
        for symbol, quantity in store.peer_positions(cfg.peer_db_paths).items():
            believed[symbol] = believed.get(symbol, 0) + quantity
        out["reconciled"] = reported == believed
    except Exception:
        pass

    rows, stock, unrealised = [], Decimal(0), Decimal(0)
    for symbol, quantity, entry_price, invalidation in held:
        entry = Decimal(entry_price)
        try:
            now = finnhub.quote(symbol, cfg.finnhub_key or "")
        except Exception:
            now = None
        pnl = pct = None
        if now is not None:
            pnl = (now - entry) * quantity
            pct = (now / entry - 1) * 100
            stock += now * quantity
            unrealised += pnl
        rows.append({
            "symbol": symbol, "quantity": quantity, "entry": entry, "now": now,
            "pnl": pnl, "pct": pct,
            "target": entry * (Decimal(1) + cfg.take_profit) if cfg.take_profit else None,
            "stop": Decimal(invalidation) if invalidation is not None else None,
        })
    out["positions"] = rows
    out["stock"] = stock
    out["unrealised"] = unrealised
    if out["cash"] is not None:
        out["equity"] = out["cash"] + stock

    # Total since inception, rather than a "realised" figure.
    #
    # Deliberate: realised and unrealised do not cleanly partition the
    # P&L here. Commissions on *open* positions are already spent but are
    # not in the mark-to-market, so they sit between the two definitions
    # -- working the numbers on 2026-11-19 gave -99.84 one way and -94.84
    # the other, a $5.00 gap that is exactly the five open positions'
    # commissions. A mail that invites that question has failed at being
    # readable. Equity against the allocation is unambiguous and is the
    # number that actually matters.
    if out["equity"] is not None:
        out["total"] = out["equity"] - cfg.allocation_usd
    return out


# A hung ssh has to become an unreachable arm within one digest run, not a
# digest that never sends -- the same reasoning as the broker and Finnhub
# timeouts already in this file, just for a transport that previously had
# no reason to exist here.
SSH_TIMEOUT = 10


def local_arm(cfg) -> dict:
    """This box's own standing, computed in-process rather than over SSH.

    Reuses `arm_summary.summary` rather than reshaping `gather`'s output:
    the scoreboard puts every arm's figure side by side, and deriving the
    local row from `gather`'s live broker/Finnhub view while every peer's
    row comes from its last *marked* run would leave two different
    numbers both claiming to be "this arm's equity" on the same line.
    One source for the row shape keeps the comparison honest.

    Guarded like every other lookup in this file: an unreadable local
    database renders the same unreachable shape a peer would, rather than
    raising and losing the whole mail.
    """
    try:
        conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    except Exception:
        return {"book": cfg.book or "robofolio", "unreachable": True}
    try:
        return arm_summary.summary(conn, cfg)
    except Exception:
        return {"book": cfg.book or "robofolio", "unreachable": True}
    finally:
        conn.close()


def box_arms(books=crypto.BOOKS, root: Path = crypto.ROOT) -> list[dict]:
    """The BTC or noise books, which run on this box beside the quant book.

    Same row shape and same guards as `local_arm`. The supervisor log is
    withheld because its verdict is about the quant book: passing it
    through would print another book's FAIL against each of these.
    """
    rows = []
    for book in books:
        try:
            conn = sqlite3.connect(f"file:{book.db_path(root)}?mode=ro", uri=True)
            try:
                rows.append(
                    arm_summary.summary(conn, book, supervisor_log=Path(os.devnull))
                )
            finally:
                conn.close()
        except Exception:
            rows.append({"book": book.book, "unreachable": True})
    return rows


def collect_arms(
    local: dict, peers: Sequence[str], runner=subprocess.run
) -> list[dict]:
    """Every arm's standing: `local` first, then each `host:arm` peer.

    Transport is `ssh <host> arm-summary`, run against a key pinned in
    the peer's authorized_keys with command="...", so a leaked credential
    can do nothing but print that JSON. Never raises -- the same rule
    `gather` already holds for its own lookups, because a digest that
    raises sends nothing, and nothing is worse than a gap.

    The `arm` half of `host:arm` is what labels an unreachable row: when
    nothing comes back, the peer's own `book` field is exactly the thing
    that did not arrive, so the only name left to show is the one the
    operator gave it when wiring ROBOFOLIO_PEER_ARMS up.

    An empty `peers` is reported as its own state rather than silently
    meaning "this box has no peers". Nothing in this repo sets
    ROBOFOLIO_PEER_ARMS -- it lives in `~/.env.<arm>`, outside git -- so
    an unconfigured collector is what a freshly deployed box *is*, and
    since the signal box stopped mailing its own digest there is no
    longer any such thing as a legitimately peerless collector. Left
    indistinguishable, the two produced a clean, complete-looking email
    with a whole live arm absent from it and nothing in the subject,
    which is the one outcome this email exists to prevent. The marker is
    a note about the list, not a row in it, which is why it carries no
    `book` and why the renderers exclude it from their counts.

    `local` goes through `_plausible_arm` too. It was appended unchecked
    on the reasoning that this box's own database is trustworthy, but
    `runs.run_date` is TEXT with no CHECK constraint, so a non-ISO date
    written there raises exactly where a bad peer field used to -- and
    there is no reason this arm should be trusted more than a peer's.
    """
    local_book = local.get("book") if isinstance(local, dict) else None
    arms = [
        local if _plausible_arm(local)
        else {"book": local_book or "robofolio", "unreachable": True}
    ]
    if not peers:
        arms.append({"peers_unconfigured": True})
    for peer in peers:
        host, _, arm_name = peer.partition(":")
        try:
            result = runner(
                ["ssh", host, "arm-summary"],
                capture_output=True, text=True, timeout=SSH_TIMEOUT,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr or "ssh exited nonzero")
            parsed = json.loads(result.stdout)
            if not _plausible_arm(parsed):
                raise ValueError("arm-summary output is not a usable arm")
            arms.append(parsed)
        except Exception:
            arms.append({"book": arm_name or host, "unreachable": True})
    return arms


def _plausible_arm(parsed) -> bool:
    """True if `parsed` is shaped enough for the rest of this file to
    render without raising.

    `collect_arms` is the one place untrusted remote JSON enters this
    file -- `json.loads` succeeding only proves `parsed` is *some* valid
    JSON value, not that it is a dict, and nothing downstream (`arms_alarm`
    parsing `marked_on` as a date, `scoreboard_section` parsing `equity`
    and `allocation` as a `Decimal`) guards against the fields it reads
    being present but wrong. A single bad field from one peer used to be
    able to raise three functions later and take the whole mail down
    with it, which was never that peer's box to do. So every field those
    functions actually read is checked once, here, and a failure
    degrades just this one row to unreachable -- the same shape a dead
    ssh already produces.
    """
    if not isinstance(parsed, dict):
        return False
    marked_on = parsed.get("marked_on")
    if marked_on is not None:
        try:
            date.fromisoformat(marked_on)
        except (TypeError, ValueError):
            return False
    for key in ("equity", "allocation"):
        value = parsed.get(key)
        if value is not None:
            try:
                number = Decimal(value)
            except (TypeError, InvalidOperation):
                return False
            # `Decimal` constructs NaN/Infinity/-Infinity without
            # raising, and `json` accepts the bare tokens for them by
            # default -- the same default this file's own `arm_summary`
            # uses to dump its JSON, so a peer whose own arithmetic ever
            # divides by zero can emit this legitimately. "didn't raise"
            # is not "usable": `arrow_pct`'s `pct < 0` on a NaN raises
            # `InvalidOperation` regardless.
            if not number.is_finite():
                return False
    # `supervisor_outcome`/`supervisor_fails`/`supervisor_checks`: added
    # when this box started collecting a peer's hourly supervisor
    # standing. `scoreboard_section` feeds `supervisor_checks` straight
    # into `" ".join(...)` -- a non-list raises `TypeError` there, and a
    # bare string is the sneaky case: `str` is itself iterable, so
    # `" ".join("notalist")` does not raise at all, it just silently
    # renders "n o t a l i s t" character by character. Both have to be
    # caught here, the same as a bad `equity` already is, so one peer's
    # bad shape degrades only that row rather than raising three
    # functions later and taking every arm in the mail down with it.
    outcome = parsed.get("supervisor_outcome")
    # The vocabulary is fixed by runner/supervise.py's own _STATUS_ORDER
    # (mirrored, not imported, same as arm_summary._OUTCOME_ORDER's own
    # reasoning for not reaching into that module's private constant).
    if outcome is not None and outcome not in ("ok", "warn", "fail"):
        return False
    fails = parsed.get("supervisor_fails")
    if fails is not None and not isinstance(fails, str):
        return False
    checks = parsed.get("supervisor_checks")
    if checks is not None and (
        not isinstance(checks, list) or not all(isinstance(c, str) for c in checks)
    ):
        return False
    return True


def build_lines(now_et, cfg, summary: dict, state: dict, trades: list[str],
                trade_count, probes: list[str], checks: list[str],
                arms: Sequence[dict]) -> list[str]:
    """The whole message as lines.

    Separate from `main` so the column budget can be asserted against the
    *assembled* message rather than block by block. Per-block tests passed
    while the header and footer -- written inline in `main` and therefore
    untested -- overflowed twice, which is how a two-character footer made
    the mail wrap on a phone.
    """
    lines = [
        # The book name *replaces* "robofolio" rather than extending it.
        # Appending it reads "robofolio quant \u00b7 Fri 20 Nov 2026" at 33
        # characters against a 31-column budget, which wraps on a phone --
        # the exact failure this file was reworked twice to fix. The
        # subject line already carries "robofolio", so inside the message
        # the book name alone is unambiguous and fits in 23.
        f"{cfg.book or 'robofolio'} \u00b7 {now_et:%a %d %b %Y}",
        f"{summary['verdict']}",
        "",
    ]
    # Above the existing single-arm detail, not folded into it: the
    # scoreboard is every arm accounted for, the detail below is still
    # only this box's own.
    lines += scoreboard_section(arms, now_et.date().isoformat())
    lines += [""]
    lines += portfolio_section(
        state["equity"], state["cash"], state["stock"], state["high_water"],
        state["total"], state["unrealised"], cfg.allocation_usd,
        cfg.drawdown_limit, len(state["positions"] or []),
    )
    lines += [""] + heading("TRADES", trade_count if trade_count is not None else "?") + trades
    lines += [""] + heading("OPEN POSITIONS", len(state["positions"] or []))
    lines += positions_section(state["positions"])
    lines += [""] + heading("TODAY'S RUN") + run_section(summary, state["reconciled"])
    lines += [""] + heading("PROBLEMS") + problems_section(summary["lines"])
    lines += [""] + heading("CHECKS") + checks
    if probes:
        lines += [""] + heading("PROBES") + probes
    lines += [
        "",
        "  healthchecks.io alerts if a",
        "  run never happened; this",
        "  reports the runs that did.",
    ]
    return lines


def main() -> int:
    now_et = datetime.now(EASTERN)
    date_stamp = now_et.date().isoformat()
    cfg = load_config(os.environ)

    runner_lines = todays_entries(SOURCES[0][1], date_stamp)
    summary = summarise_run(runner_lines)
    summary["lines"] = runner_lines
    state = gather(cfg, date_stamp)
    trades, trade_count = trades_section(
        lambda: broker.trades(cfg.gateway_base, cfg.account_id), date_stamp
    )
    probes: list[str] = []
    for title, path in SOURCES[1:]:
        probes += probe_line(title, path, date_stamp)
    checks, failed_checks = checks_section(todays_entries(SUPERVISOR_LOG, date_stamp))
    # cfg.peer_arms defaults to empty and nothing in this repo sets it --
    # it is an operator step in ~/.env.<arm>. `collect_arms` reports that
    # state rather than quietly mailing a single-arm digest that looks
    # complete; see its docstring.
    arms = (
        collect_arms(local_arm(cfg), cfg.peer_arms)
        + box_arms()
        + box_arms((*runnoise.BOOKS, noise.COINS), noise.ROOT)
    )

    equity = state["equity"]
    headline = f"equity {_fmt(equity)}" if equity is not None else "equity unknown"
    if equity is not None and state["high_water"]:
        headline += f" ({equity / state['high_water'] * 100 - 100:+.2f}%)"
    # The label is in the subject because two boxes mail the same
    # address on the same schedule, and without it the only thing
    # separating a signal digest from a quant one is the equity figure.
    label = f" {cfg.book}" if cfg.book else ""
    # A failure goes in the subject, ahead of the trade count, because the
    # subject is the only part of this mail that gets read every day. It
    # sits after the date so the recognisable prefix is unchanged and a
    # filter on it still matches.
    alarm = f"{failed_checks} CHECK(S) FAILED \u00b7 " if failed_checks else ""

    send_digest(
        now_et, cfg, date_stamp, summary, state, trades, trade_count, probes,
        checks, arms, label, alarm, headline,
    )
    return 0


# Generous for a one-line subject -- long enough that the exception's
# own message is still legible, short enough that a 5,000-character
# message (measured) cannot turn a subject line into the entire mail.
_SUBJECT_EXC_MAX = 120


def send_digest(
    now_et, cfg, date_stamp, summary, state, trades, trade_count, probes,
    checks, arms, label, alarm, headline,
    build=build_lines, sender=notify.send,
) -> tuple[list[str], bool]:
    """Assemble the message and send it, never letting a rendering bug
    cost the whole mail.

    This is the second time one bad value has threatened to take the
    digest down entirely -- the first was a peer's untrusted JSON, fixed
    at `collect_arms`. A guard scoped to that one cause only ever covers
    that one cause; the next one will not look like it. So the guard is
    here instead, around assembly itself: anything from here to the
    send that raises -- a future arm, a future field, anything, caught
    as broadly as `BaseException` so even a `SystemExit` mid-assembly
    does not slip past it -- gets a mail out before whatever it was is
    allowed to finish having its say (see the `isinstance` check below).
    A digest that raises sends nothing, and nothing is indistinguishable
    from a dead box; a mail that says "I broke" is not.

    Also owns the `digest for {date}: {n} line(s), sent={sent}` print a
    later task's dead-man reads from `digest.log`, rather than leaving
    it to `main`, specifically so it still runs on the path that
    re-raises. On that path the process did do its work -- it built a
    fallback and actually sent mail -- so the log has to say so before
    the exception leaves this function, or the dead-man fires a second,
    false alarm ("nothing ran") on top of the real one ("it failed").

    The arms warning is computed here rather than by `main` for the same
    reason: outside this `try` it was the one remaining path that could
    send nothing at all. `_plausible_arm` can only check that a peer's
    `marked_on` parses, so a peer reporting a date near `date.max` used
    to raise `OverflowError` in `_missed_a_trading_day` -- escaping
    `main()` with no email *and* no digest.log line, which leaves the
    dead-man as the only thing that notices.
    """
    try:
        arms_warning = arms_alarm(arms, date_stamp)
        # The check alarm goes ahead of the arms warning. Measured the
        # other way round, `CHECK(S) FAILED` began at character 47 --
        # outside the ~40 characters of subject a phone shows in a
        # preview, which is where this alarm has to be read if it is
        # going to be read at all. It is also the marker a mail filter
        # already watches for.
        subject = (
            f"robofolio{label} {date_stamp}: {alarm}{arms_warning}"
            f"{trade_count_suffix(trade_count)} \u00b7 {headline}"
        )
        lines = build(
            now_et, cfg, summary, state, trades, trade_count, probes, checks, arms
        )
        body = "\n".join(lines) + "\n"
        sent = sender(subject, body, html=to_html(lines, subject))
    except BaseException as exc:
        # Deliberately not folded into the subject built above: that
        # subject's own construction is inside this same try, so it may
        # be exactly what failed. A plain, separately-built fallback is
        # what still has to reach the reader when everything else can't
        # be trusted. "FAILED" is placed first so a mail filter watching
        # for it cannot miss it behind a long exception message.
        #
        # Collapsed to one line and capped before it ever reaches the
        # subject or the body: an exception's `str()` has no length or
        # line-count limit of its own, and "the subject is one line" is
        # a real invariant even though nothing enforces a mail header's
        # length -- it can render oddly in a client, and a future
        # line-based reader of digest.log would break on an embedded
        # newline.
        named = " ".join(f"{type(exc).__name__}: {exc}".split())[:_SUBJECT_EXC_MAX]
        subject = f"robofolio{label} {date_stamp}: DIGEST FAILED TO RENDER \u00b7 {named}"
        # The body carries the same capped text the subject does, not
        # just a label naming it -- one line ("  could not render:
        # ValueError:") ran out of room before any of the message
        # itself appeared, which left the body pure decoration for a
        # reader who opened the mail rather than reading the subject.
        lines = ["  DIGEST FAILED TO RENDER"[:WIDTH]]
        lines += [f"  {row}" for row in textwrap.wrap(named, WIDTH - 2)]
        body = "\n".join(lines) + "\n"
        sent = sender(subject, body)
        print(f"digest for {date_stamp}: {len(lines)} line(s), sent={sent}")
        # `BaseException`, not `Exception`, so a `SystemExit` or
        # `KeyboardInterrupt` during assembly still gets a mail out --
        # the gap this whole function exists to close, just for a
        # narrower class if left at `Exception`. But catching it is not
        # the same as swallowing it: anything that is not an ordinary
        # `Exception` keeps its own semantics and propagates once the
        # mail -- and the log line above, which must precede it -- are
        # both already done.
        if not isinstance(exc, Exception):
            raise
        return lines, sent
    print(f"digest for {date_stamp}: {len(lines)} line(s), sent={sent}")
    return lines, sent


if __name__ == "__main__":
    sys.exit(main())
