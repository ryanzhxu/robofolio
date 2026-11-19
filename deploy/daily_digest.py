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

import os
import sqlite3
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import broker, finnhub, notify  # noqa: E402
from runner.config import load_config  # noqa: E402

HOME = Path.home() / "robofolio"
SOURCES = [
    ("Daily runner", HOME / "runner.log"),
    ("Price probe", HOME / "price_probe.log"),
    ("Buy zone probe", HOME / "buy_zone_probe.log"),
    ("Latency probe", HOME / "latency_probe.log"),
    ("Order path test (one-shot)", HOME / "order_path_test.log"),
]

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
    ref = f"  ref {t.order_ref}" if t.order_ref else ""
    venue = f" on {t.exchange}" if t.exchange else ""
    return (
        f"  {et_clock(t.time):>12}  {t.side:<4} {_number(t.quantity, 'g'):>6} "
        f"{t.symbol:<6} @ {_number(t.price):>10}{venue:<10}"
        f"  fee {_number(t.commission)}{ref}"
    )


def trades_section(
    fetch: Callable[[], list[broker.Trade]], date_stamp: str
) -> tuple[str, int | None]:
    """(rendered section, count) for today's fills; count is None if unknown.

    `fetch` is injected so this is testable without a gateway, and its
    failure is caught here rather than allowed to kill the mail: a digest
    that does not send because the broker was down reports nothing at all,
    which is the one outcome worse than reporting a gap.
    """
    try:
        rows = todays_trades(fetch(), date_stamp)
    except Exception as exc:
        return f"  (could not read trades from the broker: {exc})", None
    if not rows:
        return "  (no trades today)", 0
    rows = sorted(rows, key=lambda t: t.time)
    return "\n".join(format_trade(t) for t in rows), len(rows)


def trade_count_suffix(count: int | None) -> str:
    """The subject-line phrase for `count`, keeping unknown distinct from zero."""
    if count is None:
        return "trades unknown"
    if count == 0:
        return "no trades"
    return f"{count} trade" if count == 1 else f"{count} trades"


def _fmt(value, places: int = 2, width: int = 0) -> str:
    """A number for a column, or a dash when it is not known."""
    if value is None:
        return "-".rjust(width)
    return f"{value:,.{places}f}".rjust(width)


def portfolio_section(
    equity, cash, stock, high_water, total, unrealised, allocation, drawdown_limit, open_count
) -> str:
    """Where the money is. The question the mail exists to answer first."""
    if equity is None or high_water is None or not high_water:
        return "  (portfolio state unavailable)"
    change = (equity / high_water - 1) * 100
    halt_at = -(drawdown_limit * 100)
    return "\n".join([
        f"  equity        {_fmt(equity, 2, 12)}   vs high-water {_fmt(high_water, 2, 11)}"
        f"   {change:+.2f}%",
        f"  cash          {_fmt(cash, 2, 12)}",
        f"  stock         {_fmt(stock, 2, 12)}",
        f"  unrealised    {_fmt(unrealised, 2, 12)}   on {open_count} open position(s)",
        f"  total P/L     {_fmt(total, 2, 12)}   since the {_fmt(allocation, 2, 0)} allocation",
        f"  halt at       {halt_at:>11.2f}%   headroom {change - halt_at:>+10.2f} points",
    ])


def positions_section(rows) -> str:
    """Open positions, with where each one has to get to."""
    if rows is None:
        return "  (positions unavailable)"
    if not rows:
        return "  (none)"
    out = [f"  {'sym':<6}{'qty':>5}{'entry':>11}{'now':>11}{'P/L':>10}{'%':>9}{'target':>11}{'stop':>11}"]
    for r in rows:
        pct = f"{r['pct']:+.2f}%" if r["pct"] is not None else "-"
        out.append(
            f"  {r['symbol']:<6}{r['quantity']:>5}{_fmt(r['entry'], 2, 11)}"
            f"{_fmt(r['now'], 2, 11)}{_fmt(r['pnl'], 2, 10)}{pct:>9}"
            f"{_fmt(r['target'], 2, 11)}{_fmt(r['stop'], 2, 11)}"
        )
    return "\n".join(out)


def summarise_run(lines: list[str]) -> dict:
    """Run-level facts from the log, which is the only place they exist."""
    verdict = next(
        (l.split("run finished: ")[-1] for l in reversed(lines) if "run finished" in l),
        "no runner entry today",
    )
    screened = next(
        (l.split("screened ")[-1].split(" candidates")[0]
         for l in lines if "screened" in l and "candidates" in l),
        None,
    )
    return {
        "verdict": verdict,
        "screened": screened,
        "unreachable": sum(1 for l in lines if "entry signal unreachable" in l),
        "candidates": sum(1 for l in lines if "corrected" in l and "buy_now" in l),
        "opened": sum(1 for l in lines if ": open " in l),
        "closed": sum(1 for l in lines if ": close " in l),
        "fallbacks": sum(1 for l in lines if "no execution found" in l),
    }


def run_section(summary: dict, reconciled) -> str:
    rec = {True: "yes", False: "NO -- the next run will halt", None: "unknown"}[reconciled]
    assessed = None
    if summary["screened"] and summary["screened"].isdigit():
        assessed = int(summary["screened"]) - summary["unreachable"]
    return "\n".join([
        f"  verdict       {summary['verdict']}",
        f"  universe      {summary['screened'] or '-'} screened, "
        f"{assessed if assessed is not None else '-'} assessed, "
        f"{summary['unreachable']} unreachable",
        f"  candidates    {summary['candidates']} qualified",
        f"  orders        {summary['opened']} opened, {summary['closed']} closed",
        f"  reconciled    {rec}",
    ])


# Patterns worth surfacing, in the order a reader should care about them.
_PROBLEM_KINDS = (
    ("halt", "halted"),
    ("reconciliation failed", "book/broker reconciliation failed"),
    ("not submitted", "order not submitted"),
    ("no execution found", "fill recorded at the limit, not the broker's price"),
    ("could not apply fill", "fill could not be applied to the book"),
    ("SIGNALS UNUSABLE", "signals unusable"),
    ("entry signal unreachable", "symbol skipped, signals service unreachable"),
    ("degraded", "run degraded"),
)


def problems_section(lines: list[str]) -> str:
    """Errors grouped by kind and counted.

    Listing them one per line is what made the old mail unreadable: 72
    unreachable symbols is one problem repeated, not 72 problems.
    """
    found = []
    for needle, label in _PROBLEM_KINDS:
        hits = [l for l in lines if needle in l]
        if not hits:
            continue
        example = hits[0].split("] ")[-1].strip()
        if len(example) > 150:
            example = example[:150] + "..."
        count = f" x{len(hits)}" if len(hits) > 1 else ""
        found.append(f"  {label}{count}\n      {example}")
    return "\n".join(found) if found else "  (none)"


def latest_probe_block(path: Path, date_stamp: str) -> str:
    """The last block from a probe log today, not every block.

    Four price probes a day is four near-identical tables; the last one is
    the one that describes the close.
    """
    lines = todays_entries(path, date_stamp)
    if not lines:
        return "  (nothing logged today)"
    starts = [i for i, l in enumerate(lines) if l.startswith("===")]
    block = lines[starts[-1]:] if starts else lines
    if block and block[0].startswith("==="):
        # The block's own header duplicates the section heading above it;
        # keep only the timestamp it carries.
        stamp = block[0].strip("= ").replace("price probe ", "").replace("buy zone probe ", "")
        block = [f"  at {stamp}"] + block[1:]
    if len(block) > 14:
        block = block[:14] + [f"  ... {len(block) - 14} more line(s)"]
    return "\n".join(block)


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
        out["reconciled"] = reported == {s: q for s, q, _e, _i in held}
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


def main() -> int:
    now_et = datetime.now(EASTERN)
    date_stamp = now_et.date().isoformat()
    cfg = load_config(os.environ)

    runner_lines = todays_entries(SOURCES[0][1], date_stamp)
    summary = summarise_run(runner_lines)
    state = gather(cfg, date_stamp)
    trades, trade_count = trades_section(
        lambda: broker.trades(cfg.gateway_base, cfg.account_id), date_stamp
    )

    equity = state["equity"]
    headline = f"equity {_fmt(equity)}" if equity is not None else "equity unknown"
    if equity is not None and state["high_water"]:
        headline += f" ({equity / state['high_water'] * 100 - 100:+.2f}%)"
    subject = f"robofolio {date_stamp}: {trade_count_suffix(trade_count)} · {headline}"

    blocks = [
        f"robofolio {date_stamp} ({now_et:%A})",
        f"{summary['verdict']}",
        "",
        "PORTFOLIO",
        portfolio_section(
            equity, state["cash"], state["stock"], state["high_water"],
            state["total"], state["unrealised"], cfg.allocation_usd,
            cfg.drawdown_limit, len(state["positions"] or []),
        ),
        "",
        f"TRADES TODAY on {cfg.account_id or '(no account configured)'}",
        trades,
        "",
        "OPEN POSITIONS",
        positions_section(state["positions"]),
        "",
        "TODAY'S RUN",
        run_section(summary, state["reconciled"]),
        "",
        "PROBLEMS",
        problems_section(runner_lines),
    ]

    for title, path in SOURCES[1:]:
        lines = todays_entries(path, date_stamp)
        if not lines:
            continue
        blocks += ["", f"{title.upper()} (latest)", latest_probe_block(path, date_stamp)]

    blocks += [
        "",
        "healthchecks.io remains the alert for a run that never happened;",
        "this message only reports runs that did.",
    ]
    message = "\n".join(blocks) + "\n"

    sent = notify.send(subject, message)
    print(f"digest for {date_stamp}: {len(message.splitlines())} line(s), sent={sent}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
