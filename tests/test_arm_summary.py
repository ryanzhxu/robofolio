"""Tests for deploy.arm_summary -- one arm's standing as a JSON object.

`summary` is tested directly against an in-memory connection, the same
pattern test_killswitch.py uses, because it is a pure reader: no network,
no real clock. `main` is tested once, end to end against a real file-backed
database, because its entire job is the stdout contract -- that it prints
exactly the JSON object and nothing else -- which only exists at that
boundary.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deploy import arm_summary  # noqa: E402
from runner import killswitch, store  # noqa: E402
from runner.config import load_config  # noqa: E402

_SUMMARY_KEYS = {
    "book", "allocation", "equity", "uninvested", "positions",
    "run_date", "status", "halted", "closed_dates", "marked_on",
    "supervisor_outcome", "supervisor_fails", "supervisor_checks",
}


class ConnTest(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)
        store.init_schema(self.conn)
        self.cfg_quant = load_config(
            {"ROBOFOLIO_BOOK": "quant", "ROBOFOLIO_ALLOCATION_USD": "100000"}
        )


class TestSummary(ConnTest):
    def test_summary_reports_the_arms_own_allocation(self):
        # The allocation lives only in this arm's own ~/.env.<arm>, which is
        # why it is read from cfg rather than computed from anything in the
        # database.
        cfg = load_config(
            {"ROBOFOLIO_BOOK": "quant", "ROBOFOLIO_ALLOCATION_USD": "110000"}
        )
        self.assertEqual(arm_summary.summary(self.conn, cfg)["allocation"], "110000")

    def test_a_book_that_never_ran_reports_no_run_date(self):
        self.assertIsNone(arm_summary.summary(self.conn, self.cfg_quant)["run_date"])

    def test_a_run_that_recorded_no_equity_is_distinguishable_from_no_run(self):
        """`runs` upserts in two halves; a skipped day leaves a row with no mark."""
        store.log_run_mark(
            self.conn, "2026-12-20",
            equity=None, high_water_mark=Decimal("10000"),
            uninvested=Decimal("500.00"), positions=3,
        )
        s = arm_summary.summary(self.conn, self.cfg_quant)
        self.assertEqual(s["run_date"], "2026-12-20")
        self.assertIsNone(s["equity"])

    def test_a_halted_book_says_so(self):
        killswitch.trip(self.conn, "drawdown")
        self.assertTrue(arm_summary.summary(self.conn, self.cfg_quant)["halted"])

    def test_a_holiday_skip_falls_back_to_the_last_marked_run(self):
        """A market holiday must read as last-marked, not as every field null."""
        store.log_run_mark(
            self.conn, "2026-11-25",
            equity=Decimal("10500.00"), high_water_mark=Decimal("10500.00"),
            uninvested=Decimal("600.00"), positions=4,
        )
        # Thanksgiving: the outcome half only, no mark -- the real shape a
        # non-trading day leaves behind.
        store.log_run_outcome(
            self.conn, "2026-11-26", "skipped", 0, "not a US trading day",
        )
        s = arm_summary.summary(self.conn, self.cfg_quant)
        self.assertEqual(s["run_date"], "2026-11-26")
        self.assertEqual(s["status"], "skipped")
        self.assertEqual(s["equity"], "10500.00")
        self.assertEqual(s["uninvested"], "600.00")
        self.assertEqual(s["positions"], 4)
        self.assertEqual(s["marked_on"], "2026-11-25")

    def test_a_book_never_marked_reports_marked_on_as_none(self):
        """No marked row at all -- even with a run_date present from an
        outcome-only row -- must leave equity and marked_on both null, so
        "no figure" stays distinguishable from "an old figure"."""
        store.log_run_outcome(self.conn, "2026-11-26", "skipped", 0, "holiday")
        s = arm_summary.summary(self.conn, self.cfg_quant)
        self.assertIsNone(s["equity"])
        self.assertIsNone(s["marked_on"])
        self.assertEqual(s["run_date"], "2026-11-26")

    def test_marked_on_equals_run_date_on_an_ordinary_day(self):
        store.log_run_mark(
            self.conn, "2026-12-18",
            equity=Decimal("10100.00"), high_water_mark=Decimal("10100.00"),
            uninvested=Decimal("400.00"), positions=2,
        )
        store.log_run_outcome(self.conn, "2026-12-18", "ok", 1, "opened AAA")
        s = arm_summary.summary(self.conn, self.cfg_quant)
        self.assertEqual(s["marked_on"], s["run_date"])
        self.assertEqual(s["marked_on"], "2026-12-18")

    def test_closed_dates_counts_dates_not_positions(self):
        """Two closes on one date is one date; a third on another date adds one."""
        store.log_fill(
            self.conn, "2026-12-18", "AAA", "SELL", "r1", None, None,
            "101.00", "broker", 10, "1.00",
            entry_price="100.00", realized_pnl="10.00",
        )
        store.log_fill(
            self.conn, "2026-12-18", "BBB", "SELL", "r2", None, None,
            "51.00", "broker", 5, "1.00",
            entry_price="50.00", realized_pnl="5.00",
        )
        s = arm_summary.summary(self.conn, self.cfg_quant)
        self.assertEqual(
            s["closed_dates"], 1,
            "two closes on the same date must count as one date, not two",
        )

        store.log_fill(
            self.conn, "2026-12-19", "CCC", "SELL", "r3", None, None,
            "21.00", "broker", 2, "1.00",
            entry_price="20.00", realized_pnl="2.00",
        )
        s = arm_summary.summary(self.conn, self.cfg_quant)
        self.assertEqual(
            s["closed_dates"], 2,
            "three closes spread over two dates must count as two, not three",
        )


class TestSupervisorState(ConnTest):
    """The day's worst supervisor outcome and how many passes it failed.

    This is the field the signal box's own peer collector now has to carry,
    since removing its digest removed the only place its hourly supervisor
    verdict was ever mailed (see deploy/daily_digest.py's SUPERVISOR_LOG
    comment). The log is box-local, so `summary` reads it directly rather
    than through the database.
    """

    def write_log(self, lines: list[str]) -> Path:
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".log", delete=False, dir=self.tmpdir
        )
        tmp.write("\n".join(lines) + "\n")
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        return Path(tmp.name)

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: os.rmdir(self.tmpdir))

    def test_a_box_that_has_never_run_the_supervisor_reports_null(self):
        """No log at all -- a freshly deployed box -- is a normal state,
        not an error, so both fields must be null rather than raising."""
        missing = Path(self.tmpdir) / "never-written.log"
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=missing, today="2026-12-21",
        )
        self.assertIsNone(s["supervisor_outcome"])
        self.assertIsNone(s["supervisor_fails"])

    def test_an_unreadable_log_degrades_to_null_rather_than_raising(self):
        directory = Path(self.tmpdir) / "a-directory.log"
        directory.mkdir()
        self.addCleanup(directory.rmdir)
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=directory, today="2026-12-21",
        )
        self.assertIsNone(s["supervisor_outcome"])
        self.assertIsNone(s["supervisor_fails"])

    def test_a_malformed_log_degrades_to_null_rather_than_raising(self):
        log = self.write_log(["this is not a supervisor log at all", "garbage \x00 bytes"])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertIsNone(s["supervisor_outcome"])
        self.assertIsNone(s["supervisor_fails"])

    def test_a_clean_days_passes_report_ok(self):
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 supervise finished: ok (7 checks)",
            "2026-12-21T11:40:01-05:00 supervise finished: ok (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_outcome"], "ok")
        self.assertEqual(s["supervisor_fails"], "0/2")

    def test_the_whole_day_is_aggregated_not_the_latest_pass(self):
        """The pin for this change: a day whose LAST pass is ok but which
        contains an earlier fail must still report fail. `checks_section`
        was redesigned around exactly this measurement -- the conid check
        fails intermittently and the day's last pass was clean both
        measured days -- and this aggregation must not regress that."""
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 supervise finished: fail (7 checks)",
            "2026-12-21T11:40:01-05:00 supervise finished: ok (7 checks)",
            "2026-12-21T12:40:01-05:00 supervise finished: ok (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_outcome"], "fail")
        self.assertEqual(s["supervisor_fails"], "1/3")

    def test_warn_outranks_ok_but_not_fail(self):
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 supervise finished: ok (7 checks)",
            "2026-12-21T11:40:01-05:00 supervise finished: warn (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_outcome"], "warn")
        self.assertEqual(s["supervisor_fails"], "1/2")

    def test_a_pass_from_a_different_day_is_not_counted(self):
        log = self.write_log([
            "2026-12-20T23:40:01-05:00 supervise finished: fail (7 checks)",
            "2026-12-21T10:40:01-05:00 supervise finished: ok (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_outcome"], "ok")
        self.assertEqual(s["supervisor_fails"], "0/1")

    def test_an_unterminated_pass_is_not_counted_as_a_run(self):
        """Mid-flight pass (the digest/collector can run while one is in
        progress): a line with no "finished" verdict is not a pass."""
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 [OK  ] config: allocation 100000, exposure 100000",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertIsNone(s["supervisor_outcome"])
        self.assertIsNone(s["supervisor_fails"])

    def test_an_unterminated_pass_with_a_fail_line_reports_no_check_names(self):
        """`summary`'s own docstring says `[]` covers both "no pass ran"
        and "every pass was clean" -- so a mid-flight pass that already
        wrote a [FAIL] line but has not yet written its "finished" verdict
        must not leak that check name while `supervisor_outcome` is still
        null. Today the two disagreed: `supervisor_checks` was computed
        from every [FAIL]/[WARN] line regardless of whether any pass had
        actually finished."""
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 [FAIL] conids: 2 of 60 did not resolve",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertIsNone(s["supervisor_outcome"])
        self.assertEqual(s["supervisor_checks"], [])

    def test_supervisor_checks_names_the_non_ok_check(self):
        """A bare "warn" cannot tell the account's standing drawdown
        warning apart from a new one -- naming the check is what does."""
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 [WARN] drawdown: drawdown 0.06 of a 0.10 limit",
            "2026-12-21T10:40:01-05:00 supervise finished: warn (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_checks"], ["drawdown"])

    def test_supervisor_checks_are_ordered_fail_before_warn(self):
        """The pin for the truncation fix: whichever check is kept when
        `daily_digest.scoreboard_section` has to cut this list down to
        fit its column budget must always be the most serious one."""
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 [WARN] drawdown: drawdown 0.06 of a 0.10 limit",
            "2026-12-21T10:40:01-05:00 [FAIL] conids: 2 of 60 did not resolve",
            "2026-12-21T10:40:01-05:00 supervise finished: fail (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_checks"], ["conids", "drawdown"])

    def test_supervisor_checks_break_a_tie_by_frequency_then_name(self):
        log = self.write_log([
            "2026-12-21T09:40:01-05:00 [WARN] drawdown: drawdown 0.06 of a 0.10 limit",
            "2026-12-21T09:40:01-05:00 supervise finished: warn (7 checks)",
            "2026-12-21T10:40:01-05:00 [WARN] drawdown: drawdown 0.06 of a 0.10 limit",
            "2026-12-21T10:40:01-05:00 [WARN] auth: gateway session unauthenticated",
            "2026-12-21T10:40:01-05:00 supervise finished: warn (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        # drawdown hit two of today's passes, auth only one -- the more
        # frequent one leads, broken alphabetically only when tied.
        self.assertEqual(s["supervisor_checks"], ["drawdown", "auth"])

    def test_supervisor_checks_are_distinct_across_repeated_passes(self):
        log = self.write_log([
            "2026-12-21T09:40:01-05:00 [FAIL] conids: 2 of 60 did not resolve",
            "2026-12-21T09:40:01-05:00 supervise finished: fail (7 checks)",
            "2026-12-21T10:40:01-05:00 [FAIL] conids: 1 of 60 did not resolve",
            "2026-12-21T10:40:01-05:00 supervise finished: fail (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_checks"], ["conids"])

    def test_an_all_ok_day_reports_no_check_names(self):
        log = self.write_log([
            "2026-12-21T10:40:01-05:00 [OK  ] config: allocation 100000, exposure 100000",
            "2026-12-21T10:40:01-05:00 supervise finished: ok (7 checks)",
        ])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_checks"], [])

    def test_no_pass_run_today_reports_no_check_names(self):
        missing = Path(self.tmpdir) / "never-written.log"
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=missing, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_checks"], [])

    def test_a_malformed_log_reports_no_check_names_rather_than_raising(self):
        log = self.write_log(["this is not a supervisor log at all", "garbage \x00 bytes"])
        s = arm_summary.summary(
            self.conn, self.cfg_quant, supervisor_log=log, today="2026-12-21",
        )
        self.assertEqual(s["supervisor_checks"], [])


class TestMain(unittest.TestCase):
    """main() end to end: the stdout contract a later task's collector relies on."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "quant.sqlite3")
        conn = store.connect(self.db_path)
        store.init_schema(conn)
        conn.close()

    def test_main_prints_one_json_object_and_nothing_else(self):
        """The collector parses stdout; a stray print breaks it."""
        env = {
            "ROBOFOLIO_DB_PATH": self.db_path,
            "ROBOFOLIO_BOOK": "quant",
            "ROBOFOLIO_ALLOCATION_USD": "100000",
        }
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stdout(out),
        ):
            exit_code = arm_summary.main()

        self.assertEqual(exit_code, 0)
        stdout = out.getvalue()
        # Exactly one line: a banner, a progress line, or a trailing warning
        # would all add a second one and corrupt the collector's parse.
        self.assertEqual(stdout.count("\n"), 1)
        parsed = json.loads(stdout)
        self.assertEqual(set(parsed.keys()), _SUMMARY_KEYS)


if __name__ == "__main__":
    unittest.main()
