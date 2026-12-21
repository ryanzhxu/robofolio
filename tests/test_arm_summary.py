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
