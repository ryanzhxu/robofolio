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
"""

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import notify  # noqa: E402

HOME = Path.home() / "robofolio"
SOURCES = [
    ("Daily runner", HOME / "runner.log"),
    ("Price probe", HOME / "price_probe.log"),
    ("Latency probe", HOME / "latency_probe.log"),
    ("Order path test (one-shot)", HOME / "order_path_test.log"),
]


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


def main() -> int:
    now_et = datetime.now(ZoneInfo("America/New_York"))
    date_stamp = now_et.date().isoformat()

    sections, total_lines = [], 0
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

    subject = f"robofolio {date_stamp}: {verdict.split('run finished: ')[-1]}"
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
