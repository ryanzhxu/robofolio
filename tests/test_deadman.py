"""The signal box's independent check that the only email actually went
out today.

Four things this pins down, per the project's explicit ruling:
1. absence of a delivered line for today in the collector's digest.log
   mails;
2. a delivered line for today -- `sent=True`, whatever the rest of the
   mail said -- stays silent, because the collector's own notice already
   reached the operator and a second alarm on top of it would be false;
3. `sent=False` mails, because `notify.send` returns False on any
   transport failure and no mail was delivered at all -- the one state
   this script exists to catch;
4. anything that makes the marker unreadable (a dead ssh, a timeout, a
   nonzero exit, output that matches nothing) mails too, because
   "cannot tell" and "dead" must read the same to the operator -- but an
   *unset* host is neither, and stays silent.
"""

import subprocess
import unittest

from deploy import daily_digest, deadman


def _ok(stdout: str):
    def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
    return runner


class _Sender:
    """Records every call, so a test can assert whether mail went out."""

    def __init__(self):
        self.calls = []

    def __call__(self, subject, body, **kwargs):
        self.calls.append((subject, body))
        return True


class TestLastDigestDate(unittest.TestCase):
    def test_a_matching_line_yields_its_date(self):
        runner = _ok("digest for 2026-12-20: 45 line(s), sent=True\n")
        self.assertEqual(deadman.last_digest_date("quant-host", runner=runner), "2026-12-20")

    def test_a_delivered_failed_render_line_still_yields_its_date(self):
        # The "DIGEST FAILED TO RENDER" fallback path prints the exact
        # same marker line, and when its own send succeeded a mail did
        # reach the operator -- this script must not care which branch
        # produced the line, only that something was delivered.
        runner = _ok("digest for 2026-12-20: 2 line(s), sent=True\n")
        self.assertEqual(deadman.last_digest_date("quant-host", runner=runner), "2026-12-20")

    def test_an_undelivered_line_does_not_count_as_a_digest(self):
        # `notify.send` returns False on *any* transport failure -- a
        # Resend 5xx, a rejected key, a timeout, missing config -- so
        # sent=False means no mail was delivered. Counting it as seen
        # made the one state this script exists to catch indistinguishable
        # from a market holiday.
        runner = _ok("digest for 2026-12-20: 45 line(s), sent=False\n")
        self.assertIsNone(deadman.last_digest_date("quant-host", runner=runner))

    def test_the_last_delivered_line_wins_over_a_later_failed_one(self):
        # A retry that failed does not undo the mail that did arrive,
        # and a failed send after a good one must not blank the day out.
        runner = _ok(
            "digest for 2026-12-20: 45 line(s), sent=True\n"
            "digest for 2026-12-20: 2 line(s), sent=False\n"
        )
        self.assertEqual(deadman.last_digest_date("quant-host", runner=runner), "2026-12-20")

    def test_a_nonzero_exit_yields_none(self):
        def denied(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="Permission denied")
        self.assertIsNone(deadman.last_digest_date("quant-host", runner=denied))

    def test_a_timeout_yields_none_rather_than_raising(self):
        def hangs(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
        try:
            result = deadman.last_digest_date("quant-host", runner=hangs)
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"last_digest_date raised {exc!r} instead of degrading")
        self.assertIsNone(result)

    def test_output_with_no_matching_line_yields_none(self):
        runner = _ok("Permission denied (publickey).\n")
        self.assertIsNone(deadman.last_digest_date("quant-host", runner=runner))

    def test_the_latest_of_several_lines_is_used(self):
        # grep -c could in principle hand back more than one match; the
        # most recent one is the one that answers "today".
        runner = _ok(
            "digest for 2026-12-19: 40 line(s), sent=True\n"
            "digest for 2026-12-20: 41 line(s), sent=True\n"
        )
        self.assertEqual(deadman.last_digest_date("quant-host", runner=runner), "2026-12-20")

    def test_the_ssh_call_names_the_forced_command_and_a_timeout(self):
        seen = {}

        def spy(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        deadman.last_digest_date("quant-host", runner=spy)
        self.assertEqual(seen["cmd"], ["ssh", "quant-host", deadman.FORCED_COMMAND])
        self.assertEqual(seen["timeout"], deadman.SSH_TIMEOUT)


class TestCheck(unittest.TestCase):
    def test_it_mails_when_todays_digest_was_never_seen(self):
        runner = _ok("digest for 2026-12-19: 45 line(s), sent=True\n")
        sender = _Sender()

        mailed = deadman.check("quant-host", "2026-12-20", runner=runner, sender=sender)

        self.assertTrue(mailed)
        self.assertEqual(len(sender.calls), 1)
        subject, body = sender.calls[0]
        self.assertIn("2026-12-20", subject)
        self.assertIn("2026-12-19", body)

    def test_it_stays_silent_when_the_digest_arrived(self):
        runner = _ok("digest for 2026-12-20: 45 line(s), sent=True\n")
        sender = _Sender()

        mailed = deadman.check("quant-host", "2026-12-20", runner=runner, sender=sender)

        self.assertFalse(mailed)
        self.assertEqual(sender.calls, [])

    def test_a_delivered_render_failure_today_still_counts_as_seen(self):
        # The collector already mailed "DIGEST FAILED TO RENDER" for this
        # day and the send succeeded. A second alarm here, on the premise
        # that nothing came through, would be false -- the operator
        # already has a mail about it.
        runner = _ok("digest for 2026-12-20: 3 line(s), sent=True\n")
        sender = _Sender()

        mailed = deadman.check("quant-host", "2026-12-20", runner=runner, sender=sender)

        self.assertFalse(mailed)
        self.assertEqual(sender.calls, [])

    def test_a_transport_failure_today_mails_rather_than_counting_as_seen(self):
        # The case this script exists for: the collector ran, built a
        # perfectly good digest, and the send itself failed -- so the
        # inbox is empty and nothing else will ever say so. Treating
        # this as "seen" left it indistinguishable from a market
        # holiday, on the only channel this project has that works.
        runner = _ok("digest for 2026-12-20: 45 line(s), sent=False\n")
        sender = _Sender()

        mailed = deadman.check("quant-host", "2026-12-20", runner=runner, sender=sender)

        self.assertTrue(mailed)
        self.assertEqual(len(sender.calls), 1)
        self.assertIn("2026-12-20", sender.calls[0][0])

    def test_an_unset_host_says_so_rather_than_claiming_the_digest_is_dead(self):
        # Mid-setup, ROBOFOLIO_DEADMAN_HOST is empty and `ssh ""` exits
        # nonzero, which used to mail "DIGEST NOT SEEN" every weekday
        # evening while the digest was arriving perfectly. A daily false
        # alarm on the one trustworthy channel trains the reader to stop
        # looking -- the exact failure this project already names.
        sender = _Sender()

        mailed = deadman.check("", "2026-12-20", runner=_ok(""), sender=sender)

        self.assertFalse(mailed)
        self.assertEqual(sender.calls, [])

    def test_an_unset_host_never_even_reaches_ssh(self):
        # `last_digest_date` collapses every ssh failure to None, so an
        # assertion raised inside the runner would be swallowed -- the
        # call has to be counted from outside instead.
        attempts = []

        def spy(cmd, **kwargs):
            attempts.append(cmd)
            return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="")

        deadman.check("", "2026-12-20", runner=spy, sender=_Sender())

        self.assertEqual(attempts, [])

    def test_it_mails_rather_than_raising_when_the_marker_is_unreadable(self):
        """An unreadable marker is indistinguishable from a dead
        collector, and the safe reading is 'dead'."""
        def boom(cmd, **kwargs):
            raise OSError("no route to host")
        sender = _Sender()

        try:
            mailed = deadman.check("quant-host", "2026-12-20", runner=boom, sender=sender)
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"check raised {exc!r} instead of mailing")

        self.assertTrue(mailed)
        self.assertEqual(len(sender.calls), 1)
        subject, body = sender.calls[0]
        self.assertIn("2026-12-20", subject)

    def test_an_unreadable_marker_and_a_stale_marker_are_both_a_mail(self):
        # Both failure classes must look the same to the operator: one
        # mail saying "this did not arrive", whether the cause was a
        # dead ssh or a date that just isn't today's.
        stale_sender, unreadable_sender = _Sender(), _Sender()
        deadman.check(
            "quant-host", "2026-12-20",
            runner=_ok("digest for 2026-12-18: 1 line(s), sent=True\n"),
            sender=stale_sender,
        )
        deadman.check(
            "quant-host", "2026-12-20",
            runner=lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 255, stdout="", stderr=""),
            sender=unreadable_sender,
        )
        self.assertEqual(len(stale_sender.calls), 1)
        self.assertEqual(len(unreadable_sender.calls), 1)


class TestDigestLogLineFormatPinned(unittest.TestCase):
    """`deadman.DIGEST_LOG_LINE_RE` keys on a string another file prints.

    Rather than duplicate that literal here (which would pass even if
    `daily_digest.py`'s own format drifted), this drives the real
    `send_digest` to produce its actual printed line and runs *that*
    through the regex -- so a format change in the collector fails this
    test, rather than silently leaving the dead-man unable to match
    anything in production.
    """

    def test_the_regex_matches_send_digests_real_printed_line(self):
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            daily_digest.send_digest(
                now_et=None, cfg=None, date_stamp="2026-12-20", summary=None,
                state=None, trades=None, trade_count=None, probes=None,
                checks=None, arms=[], label="", alarm="", headline="ok",
                build=lambda *a, **k: ["x"], sender=lambda *a, **k: True,
            )
        printed = buf.getvalue()

        match = deadman.DIGEST_LOG_LINE_RE.search(printed)

        self.assertIsNotNone(match, f"no match in printed output: {printed!r}")
        self.assertEqual(match.group(1), "2026-12-20")

    def test_a_render_failure_line_also_matches(self):
        import contextlib
        import io

        def explodes(*a, **k):
            raise ValueError("boom")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            daily_digest.send_digest(
                now_et=None, cfg=None, date_stamp="2026-12-20", summary=None,
                state=None, trades=None, trade_count=None, probes=None,
                checks=None, arms=[], label="", alarm="", headline="ok",
                build=explodes, sender=lambda *a, **k: True,
            )
        printed = buf.getvalue()

        match = deadman.DIGEST_LOG_LINE_RE.search(printed)

        self.assertIsNotNone(match, f"no match in printed output: {printed!r}")
        self.assertEqual(match.group(1), "2026-12-20")


if __name__ == "__main__":
    unittest.main()
