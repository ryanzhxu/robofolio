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
    """One trade, narrow enough to read on a phone without wrapping.

    The order ref is dropped from this line and the venue with it: both
    are in the log, and a line that wraps on a narrow screen is harder to
    read than one that omits a detail nobody checks daily.
    """
    clock = et_clock(t.time).replace(" ET", "")
    return (
        f"  {clock:>8}  {t.side:<4}{_number(t.quantity, 'g'):>4} "
        f"{t.symbol:<6}{_number(t.price):>9}"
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


# 36 columns, chosen from the narrowest standard phone rather than from
# taste. A monospace glyph advances ~0.60 x font-size, so at a readable
# 16px an iPhone SE (375px, less 24px of padding) fits 36 characters and
# an iPhone 13 Pro fits 38. Anything wider makes iOS Mail shrink-to-fit
# the whole message instead of rendering it at size, which is how the
# previous 45-column layout read on a phone.
WIDTH = 36
RULE_HEAVY = "  " + "=" * (WIDTH - 2)
RULE_LIGHT = "  " + "-" * (WIDTH - 2)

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


def portfolio_section(
    equity, cash, stock, high_water, total, unrealised, allocation, drawdown_limit, open_count
) -> list[str]:
    """Where the money is. The question the mail exists to answer first."""
    if equity is None or high_water is None or not high_water:
        return ["  EQUITY  (unavailable)", RULE_HEAVY]
    change = (equity / high_water - 1) * 100
    halt_at = -(drawdown_limit * 100)
    return [
        f"  EQUITY  {_fmt(equity)}".ljust(WIDTH - 9) + arrow_pct(change) + "%",
        RULE_HEAVY,
        f"  cash{_fmt(cash, 2, WIDTH - 6)}",
        f"  stock{_fmt(stock, 2, WIDTH - 7)}",
        f"  unrealised{_fmt(unrealised, 2, WIDTH - 12)}",
        f"  total P/L{_fmt(total, 2, WIDTH - 11)}",
        f"  halt headroom" + f"{change - halt_at:+.2f} points".rjust(WIDTH - 15),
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
    out = [f"  {'sym':<6}{'qty':>4}{'entry':>9}{'now':>8}{'%':>7}"]
    for r in rows:
        out.append(
            f"  {r['symbol']:<6}{r['quantity']:>4}{_fmt(r['entry'], 2, 9)}"
            f"{_fmt(r['now'], 2, 8)}{arrow_pct(r['pct']):>7}"
        )
    out += ["", f"  {'':<6}{'target':>10}{'stop':>10}"]
    for r in rows:
        out.append(
            f"  {r['symbol']:<6}{_fmt(r['target'], 2, 10)}{_fmt(r['stop'], 2, 10)}"
        )
    return out


def summarise_run(lines: list[str]) -> dict:
    """Run-level facts from the log, which is the only place they exist."""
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
    return {
        "verdict": verdict,
        "screened": screened,
        "unreachable": sum(1 for l in lines if "entry signal unreachable" in l),
        "candidates": sum(1 for l in lines if "corrected" in l and "buy_now" in l),
        "opened": sum(1 for l in lines if ": open " in l),
        "closed": sum(1 for l in lines if ": close " in l),
        "fallbacks": sum(1 for l in lines if "no execution found" in l),
    }


def run_section(summary: dict, reconciled) -> list[str]:
    rec = {True: "yes", False: "NO - next run halts", None: "unknown"}[reconciled]
    assessed = "-"
    if summary["screened"] and summary["screened"].isdigit():
        assessed = int(summary["screened"]) - summary["unreachable"]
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
    out = [f"  {title:<17}ran {runs}x"]
    for line in lines:
        text = " ".join(line.split())
        if text.startswith("nearest support") and "/" in text and "+" not in text:
            # The counts sit at the far right of a padded column, so
            # truncating from the left would drop the only part worth
            # reading. Collapse the padding instead.
            out.append(f"    {text}"[: WIDTH + 8])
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
    - **overflow-x: auto** as a safety net. If a line ever does exceed the
      width, the reader scrolls that block rather than the whole message
      being scaled down.

    Font size is 16px: at ~0.60 advance that is 36 columns inside 375px
    less padding, which is the narrowest standard phone. Smaller would fit
    more columns and read worse, which is the wrong trade for a mail whose
    whole purpose is being read.
    """
    from html import escape

    out = []
    for line in lines:
        tone = tone_of(line)
        text = escape(line) or "&nbsp;"
        if tone:
            out.append(f'<span style="color:{TONES[tone]}">{text}</span>')
        else:
            out.append(text)
    body = "\n".join(out)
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
<div style="background:{BACKGROUND};color:{FOREGROUND};padding:10px 12px;
 border-radius:6px;max-width:520px;
 font:16px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace">
<pre style="margin:0;white-space:pre;overflow-x:auto;font:inherit;color:inherit">{body}</pre>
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
    subject = f"robofolio {date_stamp}: {trade_count_suffix(trade_count)} \u00b7 {headline}"

    lines = [
        f"robofolio \u00b7 {now_et:%a %d %b %Y}",
        f"{summary['verdict']}",
        "",
    ]
    lines += portfolio_section(
        equity, state["cash"], state["stock"], state["high_water"],
        state["total"], state["unrealised"], cfg.allocation_usd,
        cfg.drawdown_limit, len(state["positions"] or []),
    )
    lines += [""] + heading("TRADES", trade_count if trade_count is not None else "?") + trades
    lines += [""] + heading("OPEN POSITIONS", len(state["positions"] or [])) + positions_section(state["positions"])
    lines += [""] + heading("TODAY'S RUN") + run_section(summary, state["reconciled"])
    lines += [""] + heading("PROBLEMS") + problems_section(runner_lines)

    probes: list[str] = []
    for title, path in SOURCES[1:]:
        probes += probe_line(title, path, date_stamp)
    if probes:
        lines += [""] + heading("PROBES") + probes

    lines += [
        "",
        "  healthchecks.io alerts on a run",
        "  that never happened. This reports",
        "  runs that did.",
    ]

    body = "\n".join(lines) + "\n"
    sent = notify.send(subject, body, html=to_html(lines, subject))
    print(f"digest for {date_stamp}: {len(lines)} line(s), sent={sent}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
