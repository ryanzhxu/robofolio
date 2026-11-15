"""Tests for the end-of-day digest, specifically its trade list.

The digest had no tests at all: it was a log-tailer whose only consumer was
a human reading mail, and it was written after the suite. The trade list is
different -- it is the one part of the mail that makes a *claim about the
account* rather than quoting a log back, so a silent failure here reads as
"we did not trade today" when the truth may be "we could not tell". Those
two must never look alike, which is what most of this file pins down.
"""

import unittest
from decimal import Decimal

from deploy import daily_digest
from runner.broker import Trade


def trade(**overrides) -> Trade:
    fields = {
        "symbol": "AAPL",
        "side": "BUY",
        "quantity": Decimal("1"),
        "price": Decimal("355.40"),
        "time": "20261116-15:30:12",
        "exchange": "IEX",
        "commission": Decimal("0.01"),
        "order_ref": "robofolio-2026-11-16-AAPL",
    }
    return Trade(**(fields | overrides))


class TestTodaysTrades(unittest.TestCase):
    def test_todays_trade_is_kept(self):
        kept = daily_digest.todays_trades([trade()], "2026-11-16")
        self.assertEqual(len(kept), 1)

    def test_an_earlier_days_trade_is_dropped(self):
        # The endpoint answers with about a week of history, so without this
        # every digest would re-report the same fills until they aged out.
        rows = [trade(time="20261113-15:30:12"), trade()]
        kept = daily_digest.todays_trades(rows, "2026-11-16")
        self.assertEqual([t.time for t in kept], ["20261116-15:30:12"])

    def test_a_trade_with_an_unreadable_time_is_kept(self):
        # Shown and let the reader judge: dropping it would under-report a
        # fill that really happened.
        kept = daily_digest.todays_trades([trade(time="")], "2026-11-16")
        self.assertEqual(len(kept), 1)

    def test_a_long_but_undated_time_is_still_kept(self):
        # Only a date that is present *and* different excludes a row. A
        # length test alone would have dropped this one.
        kept = daily_digest.todays_trades(
            [trade(time="sometime-last-tuesday")], "2026-11-16"
        )
        self.assertEqual(len(kept), 1)

    def test_a_dated_row_from_another_day_is_still_dropped(self):
        kept = daily_digest.todays_trades([trade(time="20261113-20:59:59")], "2026-11-16")
        self.assertEqual(kept, [])


class TestEtClock(unittest.TestCase):
    def test_a_utc_stamp_is_shown_in_eastern(self):
        # 15:30 UTC is 10:30 ET in November -- the daily run's own slot.
        self.assertEqual(daily_digest.et_clock("20261116-15:30:12"), "10:30:12 ET")

    def test_an_unparseable_stamp_is_passed_through(self):
        self.assertEqual(daily_digest.et_clock("whenever"), "whenever")


class TestTradesSection(unittest.TestCase):
    def test_a_trade_is_rendered_with_its_numbers(self):
        section, count = daily_digest.trades_section(lambda: [trade()], "2026-11-16")
        self.assertEqual(count, 1)
        self.assertIn("BUY", section)
        self.assertIn("AAPL", section)
        self.assertIn("355.40", section)
        self.assertIn("10:30:12 ET", section)
        self.assertIn("robofolio-2026-11-16-AAPL", section)

    def test_no_trades_says_so_explicitly(self):
        section, count = daily_digest.trades_section(lambda: [], "2026-11-16")
        self.assertEqual(count, 0)
        self.assertIn("no trades", section)

    def test_an_unreachable_broker_is_not_reported_as_no_trades(self):
        # The whole point: a dead gateway must not be indistinguishable
        # from a flat day.
        def boom():
            raise OSError("connection refused")

        section, count = daily_digest.trades_section(boom, "2026-11-16")
        self.assertIsNone(count)
        self.assertNotIn("no trades", section)
        self.assertIn("could not read", section)
        self.assertIn("connection refused", section)

    def test_a_missing_number_renders_as_unknown_not_zero(self):
        section, _ = daily_digest.trades_section(
            lambda: [trade(quantity=None, price=None, commission=None)], "2026-11-16"
        )
        self.assertIn("?", section)
        self.assertNotIn("0.00", section)

    def test_several_trades_each_get_a_line(self):
        rows = [trade(), trade(symbol="NVDA", side="SELL")]
        section, count = daily_digest.trades_section(lambda: rows, "2026-11-16")
        self.assertEqual(count, 2)
        self.assertEqual(len(section.strip().splitlines()), 2)


class TestTradeCountSuffix(unittest.TestCase):
    def test_a_count_is_named_in_the_subject(self):
        self.assertEqual(daily_digest.trade_count_suffix(2), "2 trades")

    def test_one_trade_is_singular(self):
        self.assertEqual(daily_digest.trade_count_suffix(1), "1 trade")

    def test_zero_is_stated_plainly(self):
        self.assertEqual(daily_digest.trade_count_suffix(0), "no trades")

    def test_unknown_is_not_zero(self):
        self.assertEqual(daily_digest.trade_count_suffix(None), "trades unknown")


if __name__ == "__main__":
    unittest.main()
