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
"""

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import broker, notify  # noqa: E402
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
    """A trade figure for display, or "?" when the broker did not give one."""
    if value is None:
        return "?"
    return f"{value:,.{places}f}" if places == "2" else f"{value:,g}"


def format_trade(t: broker.Trade) -> str:
    ref = f"  ref {t.order_ref}" if t.order_ref else ""
    venue = f" on {t.exchange}" if t.exchange else ""
    return (
        f"  {et_clock(t.time):>12}  {t.side:<4} {_number(t.quantity, 'g'):>6} "
        f"{t.symbol:<6} @ {_number(t.price):>10}{venue}"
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
    return "\n".join(format_trade(t) for t in rows), len(rows)


def trade_count_suffix(count: int | None) -> str:
    """The subject-line phrase for `count`, keeping unknown distinct from zero."""
    if count is None:
        return "trades unknown"
    if count == 0:
        return "no trades"
    return f"{count} trade" if count == 1 else f"{count} trades"


def main() -> int:
    now_et = datetime.now(EASTERN)
    date_stamp = now_et.date().isoformat()

    cfg = load_config(os.environ)
    trades, trade_count = trades_section(
        lambda: broker.trades(cfg.gateway_base, cfg.account_id), date_stamp
    )

    sections = [f"--- Trades on {cfg.account_id or '(no account configured)'} ---\n{trades}"]
    total_lines = 0
    for title, path in SOURCES:
        lines = todays_entries(path, date_stamp)
        total_lines += len(lines)
        body = "\n".join(lines) if lines else "  (nothing logged today)"
        sections.append(f"--- {title} ---\n{body}")

    # Lead with the runner's own verdict so the subject and first line
    # answer "did anything happen" without opening the detail.
    runner_lines = todays_entries(SOURCES[0][1], date_stamp)
    verdict = next(
        (line for line in reversed(runner_lines) if "run finished" in line),
        "no runner entry today",
    )

    # The subject carries the trade count because that is the question the
    # mail exists to answer; the runner's verdict alone says "ok" on a day
    # it decided to do nothing, which reads the same as a day it traded.
    subject = (
        f"robofolio {date_stamp}: {trade_count_suffix(trade_count)}"
        f" · {verdict.split('run finished: ')[-1]}"
    )
    message = (
        f"robofolio digest for {date_stamp} ({now_et:%A})\n"
        f"{verdict}\n\n"
        + "\n\n".join(sections)
        + "\n\nhealthchecks.io remains the alert for a run that never happened;\n"
        "this message only reports runs that did.\n"
    )

    sent = notify.send(subject, message)
    print(f"digest for {date_stamp}: {total_lines} line(s), sent={sent}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
