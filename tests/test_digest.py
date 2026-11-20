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
        rows, count = daily_digest.trades_section(lambda: [trade()], "2026-11-16")

        section = "\n".join(rows)
        self.assertEqual(count, 1)
        self.assertIn("BUY", section)
        self.assertIn("AAPL", section)
        self.assertIn("355.40", section)
        # The clock drops the "ET" suffix and the order ref leaves the
        # line entirely: both are in the log, and a line that wraps on a
        # phone is worse than one that omits a detail nobody checks daily.
        self.assertIn("10:30:12", section)

    def test_no_trades_says_so_explicitly(self):
        rows, count = daily_digest.trades_section(lambda: [], "2026-11-16")

        section = "\n".join(rows)
        self.assertEqual(count, 0)
        # "(none)" under a "TRADES (0)" heading, so the word is not said
        # twice.
        self.assertIn("none", section)

    def test_an_unreachable_broker_is_not_reported_as_no_trades(self):
        # The whole point: a dead gateway must not be indistinguishable
        # from a flat day.
        def boom():
            raise OSError("connection refused")

        rows, count = daily_digest.trades_section(boom, "2026-11-16")


        section = "\n".join(rows)
        self.assertIsNone(count)
        self.assertNotIn("no trades", section)
        self.assertIn("could not read", section)
        self.assertIn("connection refused", section)

    def test_a_missing_number_renders_as_unknown_not_zero(self):
        rows, _ = daily_digest.trades_section(
            lambda: [trade(quantity=None, price=None, commission=None)], "2026-11-16"
        )
        section = "\n".join(rows)
        self.assertIn("?", section)
        self.assertNotIn("0.00", section)

    def test_several_trades_each_get_a_line(self):
        rows = [trade(), trade(symbol="NVDA", side="SELL")]
        rows, count = daily_digest.trades_section(lambda: rows, "2026-11-16")

        section = "\n".join(rows)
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


class TestPortfolioSection(unittest.TestCase):
    """The question the mail exists to answer, so it goes first."""

    def section(self, **kw):
        args = dict(
            equity=Decimal("9720.16"), cash=Decimal("1052.02"), stock=Decimal("8668.14"),
            high_water=Decimal("10000"), total=Decimal("-279.84"),
            unrealised=Decimal("-180.00"), allocation=Decimal("10000"),
            drawdown_limit=Decimal("0.10"), open_count=5,
        )
        args.update(kw)
        return daily_digest.portfolio_section(**args)

    def test_it_states_equity_and_the_drawdown(self):
        out = '\n'.join(self.section())
        self.assertIn("9,720.16", out)
        # The arrow carries the sign, so the number is a magnitude. That
        # is the layout decision, not an omission.
        self.assertIn("\u25bc 2.80%", out)

    def test_it_states_how_much_room_is_left_before_the_halt(self):
        # A drawdown percentage alone does not say how close the halt is.
        self.assertIn("+7.20 points", '\n'.join(self.section()))

    def test_missing_state_is_stated_rather_than_guessed(self):
        self.assertIn("unavailable", '\n'.join(self.section(equity=None)))
        self.assertIn("unavailable", '\n'.join(self.section(high_water=None)))

    def test_a_zero_high_water_does_not_divide_by_it(self):
        self.assertIn("unavailable", '\n'.join(self.section(high_water=Decimal("0"))))


class TestPositionsSection(unittest.TestCase):
    def row(self, **kw):
        base = dict(
            symbol="ACN", quantity=8, entry=Decimal("222.98"), now=Decimal("218.58"),
            pnl=Decimal("-35.20"), pct=Decimal("-1.97"),
            target=Decimal("234.13"), stop=Decimal("111.61"),
        )
        base.update(kw)
        return base

    def test_a_position_shows_its_target_and_its_stop(self):
        out = '\n'.join(daily_digest.positions_section([self.row()]))
        # Per-position P/L is a percentage here; the dollar total lives in
        # the portfolio block. Target and stop moved to their own block so
        # neither table wraps on a phone.
        for expected in ("ACN", "222.98", "218.58", "\u25bc 1.97", "234.13", "111.61"):
            self.assertIn(expected, out)

    def test_an_unquotable_position_still_appears(self):
        # Dropping it would hide a holding; the row shows dashes instead.
        out = '\n'.join(daily_digest.positions_section([self.row(now=None, pnl=None, pct=None)]))
        self.assertIn("ACN", out)

    def test_no_positions_says_none_rather_than_printing_a_bare_header(self):
        self.assertIn("none", "\n".join(daily_digest.positions_section([])))

    def test_unavailable_is_distinct_from_empty(self):
        self.assertIn("unavailable", "\n".join(daily_digest.positions_section(None)))


class TestRunSummary(unittest.TestCase):
    LINES = [
        "2026-11-19T10:00:02-05:00 run 2026-11-19 starting in live mode",
        "2026-11-19T10:00:12-05:00 screened 435 candidates: AAPL, MSFT",
        "2026-11-19T10:00:17-05:00 ADBE: corrected wait_for_pullback -> buy_now; 0.2% over",
        "2026-11-19T10:00:33-05:00 ANSS: skipped, entry signal unreachable: <HTTPError 503",
        "2026-11-19T10:09:38-05:00 IBM: open 8 @ 230.33976 -- screen rank 42/435",
        "2026-11-19T10:09:50-05:00 ADBE: no execution found for this order; recording at",
        "2026-11-19T10:09:50-05:00 run finished: ok, 4 action(s), 4 action(s) executed",
    ]

    def test_counts_come_from_the_log_because_only_it_knows_them(self):
        out = daily_digest.summarise_run(self.LINES)
        self.assertEqual(out["screened"], "435")
        self.assertEqual(out["unreachable"], 1)
        self.assertEqual(out["candidates"], 1)
        self.assertEqual(out["opened"], 1)
        self.assertEqual(out["fallbacks"], 1)
        self.assertIn("ok", out["verdict"])

    def test_no_runner_entry_is_said_plainly(self):
        self.assertIn("no runner entry", daily_digest.summarise_run([])["verdict"])

    def test_assessed_is_screened_minus_unreachable(self):
        out = "\n".join(daily_digest.run_section(daily_digest.summarise_run(self.LINES), True))
        self.assertIn("435 screened, 434 assessed", out)
        self.assertIn("unreachable   1", out)

    def test_a_failed_reconciliation_is_stated_with_its_consequence(self):
        out = "\n".join(daily_digest.run_section(daily_digest.summarise_run(self.LINES), False))
        self.assertIn("the next run will halt", out)

    def test_an_unknown_reconciliation_is_not_reported_as_fine(self):
        out = "\n".join(daily_digest.run_section(daily_digest.summarise_run(self.LINES), None))
        self.assertIn("unknown", out)


class TestProblemsSection(unittest.TestCase):
    def test_a_repeated_problem_is_counted_not_listed(self):
        # 72 unreachable symbols is one problem repeated, not 72 problems.
        # Listing them one per line is what made the old mail unreadable.
        lines = [f"2026-11-19 SYM{i}: skipped, entry signal unreachable: <HTTPError 503"
                 for i in range(72)]
        out = "\n".join(daily_digest.problems_section(lines))
        self.assertIn("72x", out)
        self.assertLess(len(out.splitlines()), 4)

    def test_a_clean_day_says_none(self):
        self.assertIn("none", "\n".join(daily_digest.problems_section(["run finished: ok"])))

    def test_a_halt_is_surfaced(self):
        self.assertIn("HALTED", "\n".join(daily_digest.problems_section(["run halted: drawdown"])))

    def test_a_problem_line_fits_the_layout(self):
        # Problems are now a label and a count, so an enormous log line
        # cannot widen the mail.
        out = "\n".join(daily_digest.problems_section(["2026-11-19 x: not submitted " + "y" * 500]))
        self.assertLess(max(len(l) for l in out.splitlines()), 50)


class TestWholeShareQuantities(unittest.TestCase):
    def test_an_integral_quantity_loses_its_decimal_point(self):
        # Decimal("6.0") formats as "6.0" under :g because it keeps its
        # coefficient -- correct of Decimal, wrong for a share count.
        self.assertEqual(daily_digest._number(Decimal("6.0"), "g"), "6")
        self.assertEqual(daily_digest._number(Decimal("20"), "g"), "20")

    def test_a_fractional_quantity_keeps_its_precision(self):
        self.assertEqual(daily_digest._number(Decimal("6.5"), "g"), "6.5")


class TestTradesAreChronological(unittest.TestCase):
    def test_the_day_reads_in_the_order_it_happened(self):
        later = trade(time="20261119-15:10:13", symbol="INTU")
        earlier = trade(time="20261119-15:09:52", symbol="IBM")
        section = "\n".join(daily_digest.trades_section(lambda: [later, earlier], "2026-11-19")[0])
        self.assertLess(section.index("IBM"), section.index("INTU"))
