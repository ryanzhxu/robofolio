"""The signal box's own check that the quant box's one daily email
actually went out today.

Task 2 made the quant box collect every arm and send the only email this
project now sends, which makes it a single point of failure for the only
mail path. healthchecks.io cannot be trusted to flag that: the channel is
attached and reads "ready to deliver", but two genuine DOWN transitions
produced no alert on either box, and the three things that would diagnose
it are browser-only. So this script exists to make an absent email
distinguishable from a dead machine, on a channel independently proven to
work (the digest itself).

How it knows: it reads the exact line `deploy/daily_digest.py`'s
`send_digest` already prints -- `digest for {date}: {n} line(s),
sent={sent}` -- which the collector's cron appends to
`~/robofolio/digest.log`. That line is printed exactly once per run, on
every path the digest can take: a successful render, and a render that
failed and mailed a "DIGEST FAILED TO RENDER" notice instead. This
invents no second marker of its own -- a second source of the same truth
is a second thing that can drift out of step with the first, which is
worse than no second source.

What the line has to be read for is `sent`, not just the date. A day
where the digest ran and reported its own failure must NOT trigger this
alert: `sent=True` means a mail was delivered, whatever it said, and a
second alarm on the premise that nothing came through would be false.
But `notify.send` returns False on *any* transport failure -- a Resend
5xx, a Cloudflare 403, an expired key, a timeout, missing config -- so
`sent=False` means no mail was delivered at all. Counting that as "seen"
made the single most likely cause of an empty inbox indistinguishable
from a market holiday, which is the exact indistinguishability this
script exists to remove. So `check` asks whether a digest was
*delivered* for today, and `sent=False` reads the same as no line at
all.

Transport mirrors `daily_digest.collect_arms`: one `ssh <host>
digest-marker`, against a key pinned in the quant box's authorized_keys
with `command="..."`, so the credential can do nothing but print
digest.log's own matching line back. This is the mirror image, in the
other direction, of the `arm-summary` channel Task 1/2 built -- and like
that one, wiring the actual `authorized_keys` entry is an operator step
performed by a human (see the project's HANDOFF), never generated or
performed by this script or any agent. `FORCED_COMMAND` below names what
the argument *should* be read as once that entry exists; a forced command
ignores whatever the client actually asks for, so this is documentation
of intent, not an instruction sshd obeys from this end.

An unreadable marker -- a dead ssh, a timeout, a rejected key, output
that matches nothing -- is indistinguishable from a dead collector, and
the safe reading is "dead": every one of those cases mails, exactly like
a confirmed stale date would, rather than staying silent because the
*cause* of the silence could not be determined. Silence is the one
failure this script exists to catch, so silence must never be its own
response to not knowing.

An *unset* host is the one exception, and it is not an exception to that
rule but a case outside it: with no `ROBOFOLIO_DEADMAN_HOST` there is no
collector being watched, so "DIGEST NOT SEEN" is not a cautious reading
of ambiguous evidence, it is a false claim about a box this script was
never pointed at. Mailing it every weekday evening of the manual setup
window -- while the digest arrives perfectly -- is the cried-wolf
failure this codebase names explicitly. So an unset host logs and
returns without mailing; the missing configuration surfaces in the
collector's own email instead, which is where a setup error belongs.
"""

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import notify  # noqa: E402
from runner.config import load_config  # noqa: E402

EASTERN = ZoneInfo("America/New_York")

# A hung ssh has to resolve to "cannot tell" within one run, not a script
# that never finishes -- the same convention `arm_summary` and
# `daily_digest.collect_arms` already use for their own ssh calls.
SSH_TIMEOUT = 10

FORCED_COMMAND = "digest-marker"

# Pins the exact line `deploy/daily_digest.py`'s `send_digest` prints --
# `digest for {date}: {n} line(s), sent={sent}` -- which is the only
# thing on the wire this script ever reads. Both the date and the `sent`
# flag are captured, because a line that says `sent=False` records a
# digest that was built and never delivered, which is not a digest the
# operator ever saw. `tests/test_deadman.py` drives the real
# `send_digest` to produce that line and runs it through this regex, so a
# format change there fails loudly here in CI, rather than leaving this
# script quietly unable to match anything in production.
DIGEST_LOG_LINE_RE = re.compile(
    r"digest for (\d{4}-\d{2}-\d{2}): \d+ line\(s\), sent=(True|False)"
)


def last_digest_date(host: str, runner=subprocess.run) -> str | None:
    """The most recent date `host`'s digest.log recorded a *delivered*
    digest for, or None if that cannot be determined at all.

    `runner` is injected the same way `daily_digest.collect_arms` injects
    `subprocess.run`, so a dead ssh can be simulated in a test without a
    real network. Every failure mode collapses to None here -- a
    timeout, a rejected key, a nonzero exit, output with no matching
    line, a line whose send failed -- because none of them put a mail in
    the operator's inbox, and `check` treats None exactly like "not
    today".
    """
    try:
        result = runner(
            ["ssh", host, FORCED_COMMAND],
            capture_output=True, text=True, timeout=SSH_TIMEOUT,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    delivered = [
        day for day, sent in DIGEST_LOG_LINE_RE.findall(result.stdout)
        if sent == "True"
    ]
    if not delivered:
        return None
    # The latest delivered date, in case more than one line came back --
    # a retry whose send failed does not undo the mail that did arrive.
    return delivered[-1]


def check(host: str, today: str, runner=subprocess.run, sender=notify.send) -> bool:
    """Mail if `host`'s digest has not been seen for `today`.

    Returns whether a mail was sent, so a caller (or a test) can assert
    on it without inspecting `sender`'s own call log.

    `today` is passed in rather than computed here so the comparison is
    exact and deterministic in a test; `main` supplies the real Eastern
    date for the real run.

    An empty `host` returns without mailing and without an ssh: see the
    module docstring -- there is no collector to call dead, and the
    collector's own email is where a missing setting surfaces.
    """
    if not host:
        print("deadman: ROBOFOLIO_DEADMAN_HOST is unset; no collector to check")
        return False
    seen = last_digest_date(host, runner=runner)
    if seen == today:
        return False
    subject = f"robofolio deadman {today}: DIGEST NOT SEEN"
    if seen is None:
        body = (
            "  no digest delivered today\n"
            "  (ssh failed, timed out, nothing matched,\n"
            "  or the collector's own send failed)\n"
        )
    else:
        body = f"  last delivered: {seen}\n"
    # notify.send never raises and returns a bool; a failed send must
    # not fail this script, so this call is deliberately unguarded --
    # the same choice daily_digest.send_digest makes for its own
    # sender() call, for the same reason.
    sender(subject, body)
    return True


def main() -> int:
    # load_config, not a direct os.environ read: tests/test_env_example.py
    # asserts that every ROBOFOLIO_* name documented in env.arm.example is
    # one load_config actually reads, and this is now that name's reader.
    host = load_config(os.environ).deadman_host
    today = datetime.now(EASTERN).date().isoformat()
    check(host, today)
    return 0


if __name__ == "__main__":
    sys.exit(main())
