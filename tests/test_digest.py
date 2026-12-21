"""Tests for the end-of-day digest, specifically its trade list.

The digest had no tests at all: it was a log-tailer whose only consumer was
a human reading mail, and it was written after the suite. The trade list is
different -- it is the one part of the mail that makes a *claim about the
account* rather than quoting a log back, so a silent failure here reads as
"we did not trade today" when the truth may be "we could not tell". Those
two must never look alike, which is what most of this file pins down.
"""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from deploy import daily_digest
from runner import store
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
        # Hours and minutes only; seconds cost four of 32 columns.
        self.assertIn("10:30", section)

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
        # "pts" not "points": the row budget shrank so the portfolio
        # block has margin rather than sitting on the limit.
        self.assertIn("+7.20 pts", "\n".join(self.section()))

    def test_missing_state_is_stated_rather_than_guessed(self):
        self.assertIn("unavailable", '\n'.join(self.section(equity=None)))
        self.assertIn("unavailable", '\n'.join(self.section(high_water=None)))

    def test_a_zero_high_water_does_not_divide_by_it(self):
        self.assertIn("unavailable", '\n'.join(self.section(high_water=Decimal("0"))))

    def test_the_equity_row_states_its_own_basis(self):
        # The scoreboard above this block states its percentage is
        # against allocation; this one is against high-water, and that
        # has to be said too, or the two read as the same number when
        # they diverge -- which they do every normal trading day, with
        # the arrows sometimes pointing opposite ways.
        out = '\n'.join(self.section())
        self.assertIn("high-water", out)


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
        "2026-11-19T10:09:38-05:00 ZZZ: open dropped, at position cap",
        "2026-11-19T10:09:40-05:00 IBM: BUY 8 @ 230.33976 submitted as 17058 (ref 2026-11-19-IBM-BUY)",
        "2026-11-19T10:09:41-05:00 PANW: SELL 6 @ 319.59 submitted as 17059 (ref 2026-11-19-PANW-SELL)",
        "2026-11-19T10:09:50-05:00 ADBE: no execution found for this order; recording at",
        "2026-11-19T10:09:50-05:00 run finished: ok, 4 action(s), 4 action(s) executed",
    ]

    def test_counts_come_from_the_log_because_only_it_knows_them(self):
        out = daily_digest.summarise_run(self.LINES)
        self.assertEqual(out["screened"], "435")
        self.assertEqual(out["unreachable"], 1)
        self.assertEqual(out["candidates"], 1)
        self.assertEqual(out["opened"], 1)
        self.assertEqual(out["closed"], 1)
        self.assertEqual(out["fallbacks"], 1)
        self.assertIn("ok", out["verdict"])
        self.assertEqual(out["flavour"], "signal")

    def test_a_dropped_open_is_not_counted_as_opened(self):
        """`: open ` also matches `: open dropped`, so counting decisions
        reported names the cap rejected as positions taken. Orders are
        counted off the `(ref ` lines instead."""
        out = daily_digest.summarise_run([
            "2026-11-19 AAA: open 8 @ 100 -- screen rank 1/435",
            "2026-11-19 BBB: open dropped, at position cap",
            "2026-11-19 CCC: open dropped, insufficient settled cash",
        ])
        self.assertEqual(out["opened"], 0)

    def test_the_quant_log_is_read_too(self):
        """It was briefly invisible: no "run finished" line meant a
        flawless run reported "no runner entry today"."""
        out = daily_digest.summarise_run([
            "2026-11-20T10:20:10-05:00 quant run 2026-11-20 starting in live mode",
            "2026-11-20T10:21:21-05:00 ranked 339 candidates; quoted 60; 20 actions",
            "2026-11-20T10:21:22-05:00 MRNA: BUY 25 @ 199.72 submitted as 1 (ref 2026-11-20-MRNA-BUY)",
            "2026-11-20T10:21:23-05:00 UNH: SELL 15 @ 331.14 submitted as 2 (ref 2026-11-20-UNH-SELL)",
            "2026-11-20T10:21:30-05:00 run finished: ok, 20 action(s), 20 action(s) executed",
        ])
        self.assertEqual(out["flavour"], "quant")
        self.assertEqual(out["ranked"], "339")
        self.assertEqual(out["quoted"], "60")
        self.assertEqual(out["opened"], 1)
        self.assertEqual(out["closed"], 1)
        self.assertIn("ok", out["verdict"])

    def test_the_quant_section_shows_ranked_and_quoted_not_screened(self):
        out = daily_digest.summarise_run([
            "2026-11-20 ranked 339 candidates; quoted 60; 20 actions",
            "2026-11-20 run finished: ok, 20 action(s), 20 action(s) executed",
        ])
        rendered = "\n".join(daily_digest.run_section(out, True))
        self.assertIn("ranked", rendered)
        self.assertIn("quoted", rendered)
        self.assertNotIn("screened", rendered)
        self.assertNotIn("unreachable", rendered)

    def test_no_runner_entry_is_said_plainly(self):
        self.assertIn("no runner entry", daily_digest.summarise_run([])["verdict"])

    def test_assessed_is_screened_minus_unreachable(self):
        out = "\n".join(daily_digest.run_section(daily_digest.summarise_run(self.LINES), True))
        # One fact per line: a sentence spanning them overflowed the
        # 36-column budget.
        self.assertIn("screened      435", out)
        self.assertIn("assessed      434", out)
        self.assertIn("unreachable   1", out)

    def test_a_failed_reconciliation_is_stated_with_its_consequence(self):
        out = "\n".join(daily_digest.run_section(daily_digest.summarise_run(self.LINES), False))
        self.assertIn("will halt", out)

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


class TestChecksSection(unittest.TestCase):
    """The supervisor's verdict has to reach the mail.

    It had been failing on contract resolution every hour since it was
    installed and nothing reported it, while the cron file claimed the
    digest surfaced its exit code. These pin the claim down.
    """

    # Copied verbatim from the quant box's supervise.log, 2026-12-05.
    REAL = [
        "2026-12-05T22:40:01-05:00 [OK  ] config: allocation 100000, exposure 100000",
        "2026-12-05T22:40:01-05:00 [OK  ] halt: not halted",
        "2026-12-05T22:40:01-05:00 [OK  ] auth: gateway session authenticated",
        "2026-12-05T22:40:01-05:00 [OK  ] reconciliation: 20 position(s) agree",
        "2026-12-05T22:40:01-05:00 [OK  ] drawdown: drawdown 0.0008 of a 0.10 limit",
        "2026-12-05T22:40:01-05:00 [OK  ] fill_sources: 3 of 20 recent fills at the limit",
        "2026-12-05T22:40:01-05:00 [FAIL] conids: 2 of 60 did not resolve to a US stock: MMC, BK",
        "2026-12-05T22:40:01-05:00 supervise finished: fail (7 checks)",
    ]

    def CLEAN(self, hour="23"):
        out = [l.replace("[FAIL] conids: 2 of 60 did not resolve to a US stock: MMC, BK",
                         "[OK  ] conids: 60 symbol(s) resolve to a US stock")
               .replace("22:40", f"{hour}:40")
               for l in self.REAL[:-1]]
        return out + [f"2026-12-05T{hour}:40:01-05:00 supervise finished: ok (7 checks)"]

    def test_a_real_failing_pass_names_the_check_and_the_symbols(self):
        lines, failed = daily_digest.checks_section(self.REAL)
        out = "\n".join(lines)
        self.assertEqual(failed, 1)
        self.assertIn("conids", out)
        # The symbols are the only actionable part, so they must survive
        # the column budget rather than being truncated away.
        self.assertIn("MMC, BK", out)

    def test_a_clean_day_is_one_line_and_raises_no_alarm(self):
        lines, failed = daily_digest.checks_section(self.CLEAN())
        self.assertEqual(failed, 0)
        self.assertEqual(lines, ["  all ok across 1 pass(es)"])

    def test_an_intermittent_failure_survives_a_clean_last_pass(self):
        # The defect this section was redesigned around. Measured on the
        # real log: 8 of the first 34 passes failed and the LAST pass of
        # each day was clean, so reporting the latest pass would have said
        # "all ok" on both days. The conid lookup is unstable, and a wrong
        # contract that heals before anyone looks is the dangerous case.
        lines, failed = daily_digest.checks_section(
            self.REAL + self.CLEAN("23") + self.CLEAN("00")
        )
        out = "\n".join(lines)
        self.assertEqual(failed, 1)
        self.assertIn("MMC, BK", out)
        # The ratio is the information: 1 of 3 is unstable, 3 of 3 is
        # something broken, and they must not read alike.
        self.assertIn("1/3", out)

    def test_a_persistent_failure_reads_as_every_pass(self):
        lines, _ = daily_digest.checks_section(self.REAL * 3)
        self.assertIn("3/3", "\n".join(lines))

    def test_a_warning_is_shown_but_is_not_counted_as_a_failure(self):
        warned = self.REAL[:-2] + [
            "2026-12-05T22:40:01-05:00 [WARN] config: ROBOFOLIO_HEALTHCHECK_URL is unset",
            "2026-12-05T22:40:01-05:00 supervise finished: warn (7 checks)",
        ]
        lines, failed = daily_digest.checks_section(warned)
        self.assertEqual(failed, 0)
        self.assertIn("config", "\n".join(lines))

    def test_a_silent_supervisor_is_stated_not_assumed_healthy(self):
        # An empty log means the supervisor did not run, which is itself a
        # problem. It must never render the same as "all checks passed".
        lines, failed = daily_digest.checks_section([])
        self.assertEqual(failed, 0)
        self.assertIn("has not run", "\n".join(lines))

    def test_an_unterminated_pass_is_not_reported_as_a_verdict(self):
        # The digest can run while a pass is mid-flight. A partial pass has
        # no "finished" line and must not be read as a result.
        self.assertEqual(daily_digest.checks_section(self.REAL[:3])[0],
                         ["  (supervisor has not run)"])

    def test_a_failing_check_is_not_tinted_as_a_gain(self):
        # WARN and UP are the same glyph, so a naive marker would have been
        # classified "gain" and rendered green in the HTML part.
        lines, _ = daily_digest.checks_section(self.REAL)
        self.assertEqual(daily_digest.tone_of(lines[0]), "loss")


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


class TestMobileWidth(unittest.TestCase):
    """Nothing the digest renders may exceed the column budget.

    Encoded as a test because the constraint is invisible while writing a
    line on a wide screen, and the symptom is remote: iOS Mail
    shrink-to-fits the whole message rather than wrapping one line, so a
    single long row makes the entire mail unreadable on a phone.

    36 columns comes from the narrowest standard phone, not from taste. A
    monospace glyph advances ~0.60 x font-size, so at a readable 16px an
    iPhone SE (375px, less 24px padding) fits 36.
    """

    def every_line(self, lines):
        over = [(len(l), l) for l in lines if len(l) > daily_digest.WIDTH]
        self.assertEqual(over, [], f"lines exceed {daily_digest.WIDTH} columns: {over}")

    def test_the_portfolio_block_fits(self):
        self.every_line(daily_digest.portfolio_section(
            Decimal("9720.16"), Decimal("1052.02"), Decimal("8668.14"),
            Decimal("10000"), Decimal("-279.84"), Decimal("-180.00"),
            Decimal("10000"), Decimal("0.10"), 5,
        ))

    def test_a_large_portfolio_still_fits(self):
        # Six-figure equity must not push the columns out.
        self.every_line(daily_digest.portfolio_section(
            Decimal("987654.32"), Decimal("123456.78"), Decimal("864197.54"),
            Decimal("1000000"), Decimal("-12345.68"), Decimal("-9999.99"),
            Decimal("1000000"), Decimal("0.10"), 5,
        ))

    def test_the_positions_block_fits(self):
        rows = [{
            "symbol": "GOOGL", "quantity": 1234, "entry": Decimal("3456.78"),
            "now": Decimal("3399.99"), "pnl": Decimal("-70078.26"),
            "pct": Decimal("-1.64"), "target": Decimal("3629.62"),
            "stop": Decimal("2765.42"),
        }]
        self.every_line(daily_digest.positions_section(rows))

    def test_the_run_block_fits(self):
        summary = daily_digest.summarise_run([
            "2026-11-19 screened 435 candidates: AAPL",
            "2026-11-19 run finished: degraded, 4 action(s), 4 action(s) executed",
        ])
        for reconciled in (True, False, None):
            self.every_line(daily_digest.run_section(summary, reconciled))

    def test_every_problem_label_fits(self):
        # Each kind, rendered at a four-digit count.
        lines = []
        for needle, _label in daily_digest._PROBLEM_KINDS:
            lines += [f"2026-11-19 x: {needle} detail here"] * 1234
        self.every_line(daily_digest.problems_section(lines))

    def test_the_checks_block_fits(self):
        self.every_line(daily_digest.checks_section(TestChecksSection.REAL)[0])

    def test_a_long_check_detail_wraps_rather_than_overhanging(self):
        # The conid check names every symbol it could not resolve, so its
        # detail grows without bound as the universe does.
        symbols = ", ".join(f"SYM{i}" for i in range(40))
        lines, _ = daily_digest.checks_section([
            f"2026-12-05T22:40:01-05:00 [FAIL] conids: 40 of 60 did not resolve: {symbols}",
            "2026-12-05T22:40:01-05:00 supervise finished: fail (7 checks)",
        ])
        self.every_line(lines)
        self.assertIn("SYM39", "\n".join(lines))

    def test_a_check_name_alone_cannot_widen_the_mail(self):
        lines, _ = daily_digest.checks_section([
            f"2026-12-05T22:40:01-05:00 [FAIL] {'n' * 200}: detail",
            "2026-12-05T22:40:01-05:00 supervise finished: fail (1 checks)",
        ])
        self.every_line(lines)

    def test_a_trade_line_fits_at_implausible_sizes(self):
        wide = trade(symbol="GOOGL", quantity=Decimal("9999"),
                     price=Decimal("9999.99"), commission=Decimal("12.34"))
        rows, _ = daily_digest.trades_section(lambda: [wide], "2026-11-19")
        self.every_line(rows)

    def test_the_verdict_is_trimmed_to_fit(self):
        # The runner reports the action count twice, which overflows.
        out = daily_digest.summarise_run(
            ["2026-11-19 run finished: ok, 4 action(s), 4 action(s) executed"]
        )
        self.assertLessEqual(len(out["verdict"]), daily_digest.WIDTH)


class TestMobileHtml(unittest.TestCase):
    """The HTML part has to survive iOS Mail's defaults."""

    def html(self):
        return daily_digest.to_html(["  EQUITY  9,720.16", "  ----"], "subject")

    def test_it_declares_a_viewport(self):
        # Without this iOS Mail shrink-to-fits the message, so a correct
        # layout arrives unreadably small. The single most important line.
        self.assertIn('name="viewport"', self.html())
        self.assertIn("width=device-width", self.html())

    def test_it_pins_text_size_adjustment(self):
        # iOS otherwise inflates text it judges too small, breaking the
        # column alignment it is inflating.
        self.assertIn("text-size-adjust:100%", self.html().replace(" ", ""))

    def test_it_declares_a_colour_scheme(self):
        # So iOS does not force-invert and fight the background the block
        # carries for contrast.
        self.assertIn('name="color-scheme"', self.html())

    def test_each_line_is_its_own_non_wrapping_block(self):
        # Per-line is stricter than one outer <pre>: a client that drops
        # or rewrites the wrapper still cannot wrap an individual row, and
        # `pre` keeps the spaces the columns are built from, which
        # `nowrap` would collapse.
        out = self.html().replace(" ", "")
        self.assertEqual(out.count('white-space:pre'), 2)

    def test_it_is_a_complete_document(self):
        out = self.html()
        self.assertTrue(out.startswith("<!DOCTYPE html>"))
        self.assertIn("</html>", out)

    def test_the_subject_is_escaped_into_the_title(self):
        out = daily_digest.to_html(["x"], 'a & b <script>')
        self.assertIn("&amp;", out)
        self.assertNotIn("<script>", out)


class TestAssembledMessageWidth(unittest.TestCase):
    """The budget, asserted against the whole message.

    The per-block tests passed while the header and footer overflowed,
    because those were written inline in main() and so were never
    measured. A two-character footer is enough to make the mail wrap on a
    phone, which is why the assembly is now a function.
    """

    # Four arms, each with a six-figure equity near its own allocation --
    # the shape `collect_arms` actually produces once the two arms coming
    # after signal and quant exist.
    FOUR_BIG_ARMS = [
        {"book": "signal", "allocation": "100000", "equity": "103589.15",
         "uninvested": "12000", "positions": 4, "run_date": "2026-11-19",
         "status": "ok", "halted": False, "closed_dates": 3, "marked_on": "2026-11-19"},
        {"book": "quant", "allocation": "110000", "equity": "108234.50",
         "uninvested": "8000", "positions": 6, "run_date": "2026-11-19",
         "status": "ok", "halted": False, "closed_dates": 9, "marked_on": "2026-11-19"},
        {"book": "momentum", "allocation": "100000", "equity": "97654.32",
         "uninvested": "5000", "positions": 2, "run_date": "2026-11-19",
         "status": "ok", "halted": True, "closed_dates": 1, "marked_on": "2026-11-19"},
        {"book": "swingx", "allocation": "100000", "equity": "102345.67",
         "uninvested": "3000", "positions": 1, "run_date": "2026-11-19",
         "status": "ok", "halted": False, "closed_dates": 0, "marked_on": "2026-11-17"},
    ]

    def lines(self, book="", arms=None, **overrides):
        label = book  # a class body cannot assign `book = book`

        class Cfg:
            allocation_usd = Decimal("10000")
            drawdown_limit = Decimal("0.10")
            take_profit = Decimal("0.05")
            account_id = "DUR304183"
            book = label

        summary = daily_digest.summarise_run([
            "2026-11-19 screened 435 candidates: AAPL",
            "2026-11-19 ANSS: skipped, entry signal unreachable: <HTTPError 503",
            "2026-11-19 run finished: degraded, 4 action(s), 4 action(s) executed",
        ])
        summary["lines"] = ["2026-11-19 x: entry signal unreachable: boom"] * 1234
        state = {
            "equity": Decimal("987654.32"), "cash": Decimal("123456.78"),
            "stock": Decimal("864197.54"), "high_water": Decimal("1000000"),
            "total": Decimal("-12345.68"), "unrealised": Decimal("-9999.99"),
            "reconciled": False,
            "positions": [{
                "symbol": "GOOGL", "quantity": 1234, "entry": Decimal("3456.78"),
                "now": Decimal("3399.99"), "pnl": Decimal("-70078.26"),
                "pct": Decimal("-1.64"), "target": Decimal("3629.62"),
                "stop": Decimal("2765.42"),
            }],
        }
        state.update(overrides)
        # Beyond anything a 10,000 allocation can reach, but within the
        # documented column ceiling.
        trades = [daily_digest.format_trade(trade(
            symbol="GOOGL", quantity=Decimal("9999"), price=Decimal("9999.99")
        ))]
        probes = daily_digest.probe_line("Order path test (one-shot)", Path("/nonexistent"), "x")
        checks, _ = daily_digest.checks_section(TestChecksSection.REAL)
        return daily_digest.build_lines(
            datetime(2026, 11, 19, 16, 15, tzinfo=timezone.utc), Cfg(),
            summary, state, trades, 1, probes or ["  Probe          ran 1x"],
            checks, self.FOUR_BIG_ARMS if arms is None else arms,
        )

    def test_the_book_label_does_not_overflow_the_budget(self):
        """A labelled header must still fit. Appending the book name to
        "robofolio" reaches 33 characters against a 31-column budget and
        wraps on a phone, so the label replaces it instead."""
        for book in ("quant", "signal"):
            over = [(len(l), l) for l in self.lines(book=book)
                    if len(l) > daily_digest.WIDTH]
            self.assertEqual(over, [], f"{book}: {over}")

    def test_no_line_exceeds_the_budget(self):
        over = [(len(l), l) for l in self.lines() if len(l) > daily_digest.WIDTH]
        self.assertEqual(over, [], f"over {daily_digest.WIDTH} columns: {over}")

    def test_it_still_fits_when_every_value_is_unknown(self):
        unknown = dict(
            equity=None, cash=None, stock=None, high_water=None,
            total=None, unrealised=None, positions=None, reconciled=None,
        )
        over = [(len(l), l) for l in self.lines(**unknown) if len(l) > daily_digest.WIDTH]
        self.assertEqual(over, [], f"over {daily_digest.WIDTH} columns: {over}")

    def test_an_unconfigured_collector_warns_in_the_assembled_message(self):
        # Asserted against the whole message, not the block: the warning
        # only does its job if a reader opening the mail meets it, and
        # it must not be the line that wraps on a phone.
        lines = self.lines(arms=[self.FOUR_BIG_ARMS[0], {"peers_unconfigured": True}])
        self.assertIn("PEERS NOT CONFIGURED", "\n".join(lines))
        over = [(len(l), l) for l in lines if len(l) > daily_digest.WIDTH]
        self.assertEqual(over, [], f"over {daily_digest.WIDTH} columns: {over}")

    def test_four_arms_each_failing_their_supervisor_still_fit(self):
        # Worst case for the new row: every arm carries its own
        # "supervisor: fail N/N" line on top of everything else the
        # scoreboard already carries for four arms -- the budget this
        # change has to fit inside, not just the case with none of them.
        failing_arms = [
            dict(a, supervisor_outcome="fail", supervisor_fails="24/24")
            for a in self.FOUR_BIG_ARMS
        ]
        lines = self.lines(arms=failing_arms)
        self.assertIn("supervisor: fail 24/24", "\n".join(lines))
        over = [(len(l), l) for l in lines if len(l) > daily_digest.WIDTH]
        self.assertEqual(over, [], f"over {daily_digest.WIDTH} columns: {over}")

    def test_four_arms_naming_their_worst_two_checks_still_fit(self):
        # The two longest real check names, combined with a non-ok
        # `status` line on the same arm -- the stacked worst case this
        # row's truncation has to survive at the assembled-message level,
        # not just per-block.
        named_arms = [
            dict(a, status="degraded", supervisor_outcome="fail",
                 supervisor_checks=["reconciliation", "fill_sources"])
            for a in self.FOUR_BIG_ARMS
        ]
        lines = self.lines(arms=named_arms)
        self.assertIn("supervisor: fail reconcilia", "\n".join(lines))
        self.assertNotIn("fill_sources", "\n".join(lines))
        over = [(len(l), l) for l in lines if len(l) > daily_digest.WIDTH]
        self.assertEqual(over, [], f"over {daily_digest.WIDTH} columns: {over}")

    def test_the_budget_matches_the_narrowest_standard_phone(self):
        # 32 cols x 15px x 0.60 advance + 16 own padding + 32 Mail insets
        # = 336px, inside an iPhone SE's 375px. If WIDTH is raised, this
        # arithmetic is what has to be redone.
        needed = daily_digest.WIDTH * 15 * 0.60 + 16 + 32
        self.assertLess(needed, 375)


class TestGatherReconciliation(unittest.TestCase):
    """The digest's own book-against-broker comparison, made arm-aware.

    `broker.live_positions` reports one quantity per symbol for the whole
    account, so comparing one arm's book against it prints
    `reconciled  NO - will halt` every single day on a healthy two-arm
    account -- the same one-arm-against-whole-account comparison
    `runner/supervise.py` was fixed for.

    Every lookup in `gather` is individually guarded, because a digest
    that raises sends nothing and nothing is strictly worse than a gap. An
    unreadable peer must therefore degrade to `unknown`, which the mail
    already renders distinctly from `NO - will halt`.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # No network: an unquotable position still appears, which is
        # covered by TestPositionsSection.
        quote = mock.patch.object(daily_digest.finnhub, "quote", lambda *a, **k: None)
        quote.start()
        self.addCleanup(quote.stop)

    def book(self, positions: dict[str, int], name: str = "own.db") -> str:
        path = str(Path(self.tmp.name) / name)
        conn = store.connect(path)
        store.init_schema(conn)
        conn.executemany(
            "INSERT INTO positions (symbol, quantity, entry_price, "
            "invalidation_level, opened_at) VALUES (?, ?, '100', NULL, NULL)",
            list(positions.items()),
        )
        conn.execute("INSERT INTO state (key, value) VALUES ('uninvested', '5000')")
        conn.commit()
        conn.close()
        return path

    def cfg(self, db_path: str, peer_db_paths: tuple[str, ...] = ()):
        return SimpleNamespace(
            db_path=db_path,
            peer_db_paths=peer_db_paths,
            gateway_base="https://localhost:5000/v1/api",
            account_id="DUR349510",
            finnhub_key=None,
            take_profit=Decimal("0.05"),
            allocation_usd=Decimal("10000"),
        )

    def gather(self, cfg, reported: dict[str, int]) -> dict:
        with mock.patch.object(
            daily_digest.broker, "live_positions", lambda *a, **k: reported
        ):
            return daily_digest.gather(cfg, "2026-12-19")

    def test_a_symbol_split_across_two_arms_reconciles_against_their_sum(self):
        own = self.book({"AAPL": 10})
        peer = self.book({"AAPL": 50}, name="peer.db")

        state = self.gather(self.cfg(own, (peer,)), {"AAPL": 60})

        self.assertIs(state["reconciled"], True)

    def test_a_broker_quantity_short_of_the_sum_still_reports_a_mismatch(self):
        own = self.book({"AAPL": 10})
        peer = self.book({"AAPL": 50}, name="peer.db")

        state = self.gather(self.cfg(own, (peer,)), {"AAPL": 55})

        self.assertIs(state["reconciled"], False)

    def test_a_single_arm_box_is_unchanged(self):
        own = self.book({"AAPL": 10})

        self.assertIs(self.gather(self.cfg(own), {"AAPL": 10})["reconciled"], True)
        self.assertIs(self.gather(self.cfg(own), {"AAPL": 9})["reconciled"], False)

    def test_a_peer_that_has_never_run_contributes_nothing(self):
        own = self.book({"AAPL": 10})
        absent = str(Path(self.tmp.name) / "never-ran.db")

        state = self.gather(self.cfg(own, (absent,)), {"AAPL": 10})

        self.assertIs(state["reconciled"], True)

    def test_an_unreadable_peer_degrades_to_unknown_rather_than_raising(self):
        own = self.book({"AAPL": 10})
        corrupt = Path(self.tmp.name) / "corrupt.db"
        corrupt.write_bytes(b"this is not a database")

        state = self.gather(self.cfg(own, (str(corrupt),)), {"AAPL": 10})

        # None, not False: "we could not tell" and "the books disagree"
        # must not look alike. The rest of the mail still sends.
        self.assertIsNone(state["reconciled"])
        self.assertEqual(state["cash"], Decimal("5000"))


class TestLocalArm(unittest.TestCase):
    """The local row, read in-process rather than over SSH.

    `collect_arms` needs the local arm already in the ten-key shape
    `arm_summary` defines, and this is what produces it -- by calling
    straight into `arm_summary.summary` rather than re-deriving the same
    shape from `gather`'s different, live-quoted view.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def cfg(self, db_path: str):
        return SimpleNamespace(db_path=db_path, book="signal", allocation_usd=Decimal("100000"))

    def test_a_readable_book_reports_its_own_standing(self):
        path = str(Path(self.tmp.name) / "own.db")
        conn = store.connect(path)
        store.init_schema(conn)
        store.log_run_mark(conn, "2026-12-21", "103589.15", "105000", "12000", 4)
        store.log_run_outcome(conn, "2026-12-21", "ok", 3, "3 action(s)")
        conn.close()

        arm = daily_digest.local_arm(self.cfg(path))

        self.assertEqual(arm["book"], "signal")
        self.assertEqual(arm["equity"], "103589.15")
        self.assertEqual(arm["marked_on"], "2026-12-21")
        self.assertNotIn("unreachable", arm)

    def test_a_missing_database_degrades_to_unreachable(self):
        # A read-only connection to a path that has never been created,
        # same failure class as a peer that never answers ssh.
        absent = str(Path(self.tmp.name) / "never-created.db")

        arm = daily_digest.local_arm(self.cfg(absent))

        self.assertTrue(arm["unreachable"])
        self.assertEqual(arm["book"], "signal")

    def test_a_corrupt_database_degrades_rather_than_raising(self):
        corrupt = Path(self.tmp.name) / "corrupt.db"
        corrupt.write_bytes(b"this is not a database")

        try:
            arm = daily_digest.local_arm(self.cfg(str(corrupt)))
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"local_arm raised {exc!r} instead of degrading")

        self.assertTrue(arm["unreachable"])


class TestCollectArms(unittest.TestCase):
    """The peer half of the scoreboard: one ssh per `host:arm` in
    ROBOFOLIO_PEER_ARMS, none of which may take the whole mail down.
    """

    LOCAL = {
        "book": "signal", "allocation": "10000", "equity": "9720.16",
        "uninvested": "1052.02", "positions": 5, "run_date": "2026-12-21",
        "status": "ok", "halted": False, "closed_dates": 3, "marked_on": "2026-12-21",
    }

    def test_an_unreachable_peer_still_renders_a_row(self):
        def refuses(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=refuses)

        self.assertEqual(len(arms), 2)
        self.assertIs(arms[0], self.LOCAL)
        self.assertTrue(arms[1]["unreachable"])
        # The label is ROBOFOLIO_PEER_ARMS's own, because nothing came
        # back from the peer to name the row with.
        self.assertEqual(arms[1]["book"], "quant")

    def test_an_unreachable_peer_does_not_raise(self):
        """A digest that raises sends nothing, which is worse than a gap."""
        def boom(cmd, **kwargs):
            raise OSError("no route to host")

        try:
            arms = daily_digest.collect_arms(
                self.LOCAL, ["1.2.3.4:quant", "5.6.7.8:momentum"], runner=boom
            )
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"collect_arms raised {exc!r} instead of degrading")

        self.assertEqual(len(arms), 3)
        self.assertTrue(arms[1]["unreachable"])
        self.assertTrue(arms[2]["unreachable"])

    def test_a_reachable_peer_is_parsed_from_its_json(self):
        peer = {
            "book": "quant", "allocation": "110000", "equity": "98765.43",
            "uninvested": "2200", "positions": 4, "run_date": "2026-12-21",
            "status": "ok", "halted": False, "closed_dates": 1, "marked_on": "2026-12-21",
        }

        def ok(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(peer), stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=ok)

        self.assertEqual(arms[1], peer)
        self.assertNotIn("unreachable", arms[1])

    def test_a_nonzero_exit_is_unreachable_too(self):
        # The forced command can still fail on the remote end -- a dead
        # db, a stale key -- without ssh itself hanging or erroring.
        def denied(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="Permission denied")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=denied)

        self.assertTrue(arms[1]["unreachable"])

    def test_unparseable_output_is_unreachable_too(self):
        # arm_summary's own contract is that nothing but its one line of
        # JSON ever reaches stdout; this is the collecting side of that
        # contract, in case it is ever violated.
        def noisy(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="not json", stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=noisy)

        self.assertTrue(arms[1]["unreachable"])

    def test_valid_json_that_is_not_an_object_is_unreachable_too(self):
        # `json.loads` succeeding is not the same claim as "this is a
        # dict with the fields the rest of the file assumes" -- `null`,
        # a list, and a bare string are all valid JSON documents.
        for payload in ("null", "[1, 2]", '"hello"'):
            def runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")

            arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

            self.assertTrue(arms[1].get("unreachable"), f"payload={payload!r}")

    def test_an_unparseable_marked_on_degrades_the_whole_row(self):
        peer = json.dumps({
            "book": "quant", "allocation": "110000", "equity": "98765.43",
            "marked_on": "not-a-date",
        })

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_an_unparseable_equity_degrades_the_whole_row(self):
        peer = json.dumps({
            "book": "quant", "allocation": "110000", "equity": "N/A",
            "marked_on": "2026-12-21",
        })

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_an_unparseable_allocation_degrades_the_whole_row(self):
        peer = json.dumps({
            "book": "quant", "allocation": "lots", "equity": "98765.43",
            "marked_on": "2026-12-21",
        })

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_a_non_finite_equity_degrades_the_whole_row(self):
        # Python's json module accepts bare NaN/Infinity tokens by
        # default (the same default `arm_summary.py`'s own `json.dumps`
        # uses), and `Decimal` constructs NaN/Infinity without raising --
        # so a peer whose own arm_summary ever computes an equity from
        # something like 0/0 can emit this legitimately, not just a
        # malicious one. `_plausible_arm`'s "did Decimal(value) raise"
        # check let this straight through.
        for bad in (float("nan"), float("inf"), float("-inf")):
            peer = json.dumps({
                "book": "quant", "allocation": "100000", "equity": bad,
                "marked_on": "2026-12-21",
            })

            def runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

            arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

            self.assertTrue(arms[1].get("unreachable"), f"equity={bad!r}")

    def test_a_non_finite_allocation_degrades_the_whole_row(self):
        peer = json.dumps({
            "book": "quant", "allocation": float("inf"), "equity": "98765.43",
            "marked_on": "2026-12-21",
        })

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_a_non_string_supervisor_outcome_degrades_the_whole_row(self):
        peer = json.dumps({"book": "quant", "supervisor_outcome": 1})

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_an_unknown_supervisor_outcome_word_degrades_the_whole_row(self):
        # Not just "is it a string" -- the vocabulary is fixed to
        # ok/warn/fail by runner/supervise.py's own _STATUS_ORDER.
        peer = json.dumps({"book": "quant", "supervisor_outcome": "critical"})

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_a_non_string_supervisor_fails_degrades_the_whole_row(self):
        peer = json.dumps({"book": "quant", "supervisor_fails": 24})

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_a_non_list_supervisor_checks_degrades_the_whole_row(self):
        for bad in (1, True, {"conids": 1}):
            peer = json.dumps({"book": "quant", "supervisor_checks": bad})

            def runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

            arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

            self.assertTrue(arms[1].get("unreachable"), f"supervisor_checks={bad!r}")

    def test_a_bare_string_supervisor_checks_degrades_the_whole_row(self):
        # The odd case: a str IS iterable, so unvalidated it would not
        # raise here or in `scoreboard_section` -- `" ".join("notalist")`
        # happily renders "n o t a l i s t" character by character
        # rather than failing loudly. That silent wrong answer is its
        # own kind of bad and must be rejected just as hard as a type
        # that outright raises.
        peer = json.dumps({"book": "quant", "supervisor_checks": "notalist"})

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_a_supervisor_checks_list_with_a_non_string_element_degrades_the_whole_row(self):
        peer = json.dumps({"book": "quant", "supervisor_checks": ["conids", 1]})

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        self.assertTrue(arms[1]["unreachable"])

    def test_a_malformed_supervisor_checks_degrades_only_that_peer(self):
        """The blast radius this function exists to contain: one bad
        peer's `supervisor_checks` must not take any other arm's row
        down with it -- not even that peer's own `book` label."""
        good = json.dumps({
            "book": "momentum", "allocation": "100000", "equity": "99000",
            "marked_on": "2026-12-21",
        })
        bad = json.dumps({"book": "quant", "supervisor_checks": "notalist"})

        def runner(cmd, **kwargs):
            stdout = good if "1.2.3.4" in cmd else bad
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        arms = daily_digest.collect_arms(
            self.LOCAL, ["1.2.3.4:momentum", "5.6.7.8:quant"], runner=runner
        )

        self.assertEqual(len(arms), 3)
        self.assertIs(arms[0], self.LOCAL)
        self.assertNotIn("unreachable", arms[1])
        self.assertEqual(arms[1]["book"], "momentum")
        self.assertTrue(arms[2]["unreachable"])
        self.assertEqual(arms[2]["book"], "quant")

    def test_a_malformed_supervisor_checks_does_not_break_rendering_downstream(self):
        # The exact chain the Important finding named: `scoreboard_section`
        # feeds `supervisor_checks` straight into `" ".join(...)`, which
        # raises `TypeError` on anything but a list of strings -- three
        # functions past `collect_arms`, with no guard of its own.
        peer = json.dumps({
            "book": "quant", "supervisor_outcome": "fail",
            "supervisor_checks": "notalist",
        })

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        try:
            daily_digest.scoreboard_section(arms, today="2026-12-21")
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"downstream rendering raised {exc!r} instead of degrading")

    def test_a_non_finite_equity_does_not_break_rendering_downstream(self):
        # The exact chain the reviewer reproduced: _plausible_arm let a
        # NaN equity through, _since_allocation's `pct < 0` inside
        # `arrow_pct` raised `decimal.InvalidOperation`, and nothing in
        # `main()` guarded `build_lines` -- no email at all.
        peer = json.dumps({"book": "quant", "equity": float("nan"), "allocation": "100000"})

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        try:
            daily_digest.scoreboard_section(arms, today="2026-12-21")
            daily_digest.arms_alarm(arms, today="2026-12-21")
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"downstream rendering raised {exc!r} instead of degrading")

    def test_a_malformed_peer_does_not_break_rendering_downstream(self):
        # The actual failure this pins down: `collect_arms` not raising
        # is not the same as the mail sending -- scoreboard_section and
        # arms_alarm both read `equity`/`marked_on` straight through,
        # and a peer that got past collect_arms unvalidated took the
        # whole digest down with it (InvalidOperation / ValueError).
        peer = json.dumps({"book": "quant", "equity": "N/A"})

        def runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=peer, stderr="")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=runner)

        try:
            daily_digest.scoreboard_section(arms, today="2026-12-21")
            daily_digest.arms_alarm(arms, today="2026-12-21")
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"downstream rendering raised {exc!r} instead of degrading")

    def test_ssh_is_given_a_timeout(self):
        """A hung ssh must become an unreachable arm, not a digest that
        never sends."""
        seen = {}

        def capture(cmd, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"book": "quant"}), stderr=""
            )

        daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=capture)

        self.assertIn("timeout", seen)
        self.assertIsNotNone(seen["timeout"])

    def test_no_peers_configured_is_reported_as_its_own_state(self):
        """Nothing in this repo sets ROBOFOLIO_PEER_ARMS -- it lives in
        ~/.env.<arm>, outside git -- so an empty peer list is the default
        state of a freshly deployed collector, not a box that genuinely
        has no peers. Returning just the local arm made those two look
        alike and mailed a complete-looking digest with a whole live arm
        silently absent from it."""
        arms = daily_digest.collect_arms(self.LOCAL, [], runner=lambda *a, **k: None)

        self.assertIn(self.LOCAL, arms)
        self.assertTrue(
            any(a.get("peers_unconfigured") for a in arms),
            f"no unconfigured marker in {arms!r}",
        )

    def test_an_unusable_local_arm_degrades_the_same_way_a_peer_does(self):
        """The local arm was appended unchecked, so a non-ISO `run_date`
        in the local `runs` table -- TEXT, with no CHECK constraint --
        raised on the same line a bad peer field used to. There is no
        reason this box's own book should be trusted more than a peer's.
        """
        arms = daily_digest.collect_arms(
            {"book": "signal", "marked_on": "not-a-date"}, [],
            runner=lambda *a, **k: None,
        )

        self.assertTrue(arms[0].get("unreachable"), arms[0])
        self.assertEqual(arms[0].get("book"), "signal")

    def test_a_usable_local_arm_is_passed_through_untouched(self):
        arms = daily_digest.collect_arms(
            self.LOCAL, [], runner=lambda *a, **k: None
        )
        self.assertEqual(arms[0], self.LOCAL)

    def test_a_configured_peer_adds_no_unconfigured_marker(self):
        def answers(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"book": "quant"}), stderr=""
            )

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=answers)

        self.assertEqual([a for a in arms if a.get("peers_unconfigured")], [])

    def test_an_unreachable_configured_peer_is_still_not_unconfigured(self):
        # A peer that was named and did not answer is a dead box; a peer
        # that was never named is a setup error. The operator fixes them
        # on different machines, so they must never collapse into one.
        def dead(cmd, **kwargs):
            raise OSError("no route to host")

        arms = daily_digest.collect_arms(self.LOCAL, ["1.2.3.4:quant"], runner=dead)

        self.assertEqual([a for a in arms if a.get("peers_unconfigured")], [])
        self.assertTrue(any(a.get("unreachable") for a in arms))


class TestScoreboardSection(unittest.TestCase):
    """Every arm as a row, placed above the single-arm detail."""

    def arm(self, **kw):
        base = dict(
            book="signal", allocation="100000", equity="103589.15",
            uninvested="12000", positions=3, run_date="2026-12-21",
            status="ok", halted=False, closed_dates=2, marked_on="2026-12-21",
        )
        base.update(kw)
        return base

    def test_a_healthy_arm_shows_its_book_and_equity(self):
        rows = daily_digest.scoreboard_section([self.arm()], today="2026-12-21")
        out = "\n".join(rows)
        self.assertIn("signal", out)
        # "103,589.15 is ten characters before any label" -- the
        # thousands separator and the two decimal places are the point.
        self.assertIn("103,589.15", out)

    def test_a_stale_arm_shows_its_run_date_instead_of_equity(self):
        stale_arm = self.arm(marked_on="2026-12-19")
        rows = daily_digest.scoreboard_section([stale_arm], today="2026-12-21")
        self.assertTrue(any("2026-12-19" in r for r in rows))

    def test_the_mark_date_shows_even_when_it_matches_today(self):
        # The run that writes this mark finishes hours before the digest
        # sends, so even a same-day mark is already stale against the
        # EQUITY row's live figure below it. Hiding this context exactly
        # on the days `marked_on == today` is what let the two numbers
        # read as the same thing on every normal trading day.
        rows = daily_digest.scoreboard_section(
            [self.arm(marked_on="2026-12-21")], today="2026-12-21"
        )
        self.assertTrue(any("2026-12-21" in r for r in rows))

    def test_a_never_marked_arm_says_so_rather_than_a_null(self):
        never = self.arm(equity=None, marked_on=None)
        rows = daily_digest.scoreboard_section([never], today="2026-12-21")
        out = "\n".join(rows)
        self.assertNotIn("None", out)

    def test_an_unreachable_arm_is_shown_as_unreachable(self):
        rows = daily_digest.scoreboard_section(
            [{"book": "quant", "unreachable": True}], today="2026-12-21"
        )
        self.assertIn("unreachable", "\n".join(rows))

    def test_a_halted_arm_is_flagged(self):
        rows = daily_digest.scoreboard_section([self.arm(halted=True)], today="2026-12-21")
        self.assertIn("HALT", "\n".join(rows))

    def test_a_degraded_arm_does_not_render_a_clean_row(self):
        """`status` was in the contract deliberately and read nowhere.
        A peer whose run degraded at 10:00 -- an unauthenticated gateway,
        an unreachable screener, accumulated run failures -- still writes
        its mark, so the evening row looked exactly like a healthy one.
        The local arm's degradation surfaces through `problems_section`
        from the runner log; the collector pulls no peer logs, so for a
        peer it surfaced nowhere at all."""
        rows = daily_digest.scoreboard_section(
            [self.arm(status="degraded")], today="2026-12-21"
        )
        self.assertIn("degraded", "\n".join(rows))

    def test_a_skipped_arm_also_states_its_status(self):
        rows = daily_digest.scoreboard_section(
            [self.arm(status="skipped")], today="2026-12-21"
        )
        self.assertIn("skipped", "\n".join(rows))

    def test_an_ok_arm_says_nothing_about_its_status(self):
        rows = daily_digest.scoreboard_section(
            [self.arm(status="ok")], today="2026-12-21"
        )
        self.assertNotIn("run:", "\n".join(rows))

    def test_a_failing_supervisor_shows_on_the_row(self):
        """A peer's supervisor FAIL reaches this box nowhere else -- the
        collector never pulls a peer's supervise.log, only its one-line
        aggregate from arm_summary."""
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="fail", supervisor_fails="1/24")],
            today="2026-12-21",
        )
        out = "\n".join(rows)
        self.assertIn("fail", out)
        self.assertIn("1/24", out)

    def test_a_warning_supervisor_also_shows(self):
        # Rendered the same way `status` already is: any non-ok state is
        # worth a line, even one not severe enough to mark the subject.
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="warn", supervisor_fails="1/24")],
            today="2026-12-21",
        )
        self.assertIn("warn", "\n".join(rows))

    def test_an_ok_supervisor_says_nothing(self):
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="ok", supervisor_fails="0/24")],
            today="2026-12-21",
        )
        self.assertNotIn("supervisor", "\n".join(rows))

    def test_a_supervisor_that_has_not_run_says_nothing(self):
        # None is this field's own "never ran" (see arm_summary.summary);
        # it must read as silence, not as a dash or a `None` string.
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome=None, supervisor_fails=None)],
            today="2026-12-21",
        )
        out = "\n".join(rows)
        self.assertNotIn("supervisor", out)
        self.assertNotIn("None", out)

    def test_a_non_ok_supervisor_names_the_check(self):
        """A bare "warn" cannot tell the account's standing drawdown
        warning apart from `fill_sources` newly crossing its threshold --
        both render as the same word without the check's name."""
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="warn", supervisor_checks=["drawdown"],
                       supervisor_fails="24/30")],
            today="2026-12-21",
        )
        self.assertIn("supervisor: warn drawdown", "\n".join(rows))

    def test_several_checks_render_worst_first(self):
        # Short enough that both fit inside WIDTH whole -- the truncation
        # case (where the second name does not survive at all) is its
        # own test below.
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="fail",
                       supervisor_checks=["halt", "auth"],
                       supervisor_fails="2/24")],
            today="2026-12-21",
        )
        out = "\n".join(rows)
        self.assertIn("halt", out)
        self.assertIn("auth", out)
        self.assertLess(out.index("halt"), out.index("auth"))

    def test_a_long_check_list_is_truncated_without_dropping_the_worst_one(self):
        # `supervisor_checks` already arrives worst-first (see
        # arm_summary._nonok_check_names); the row must cut the tail of
        # that joined string, not reorder or drop its head, so the most
        # serious check is never the one that disappears.
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="fail",
                       supervisor_checks=["conids", "reconciliation"],
                       supervisor_fails="1/24")],
            today="2026-12-21",
        )
        out = "\n".join(rows)
        self.assertIn("supervisor: fail conids", out)
        self.assertNotIn("reconciliation", out)
        self.assertEqual([r for r in rows if len(r) > daily_digest.WIDTH], [])

    def test_a_peer_without_check_names_falls_back_to_the_ratio(self):
        # An arm-summary from mid-rollout carries supervisor_outcome and
        # supervisor_fails but not yet supervisor_checks -- the row must
        # still say something rather than nothing.
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="fail", supervisor_fails="2/24")],
            today="2026-12-21",
        )
        self.assertIn("2/24", "\n".join(rows))

    def test_the_closed_day_count_is_rendered_and_labelled_by_what_it_counts(self):
        """`closed_dates` was computed, shipped over the wire, asserted
        in two test files and rendered in no email. It counts distinct
        days with at least one realised exit over the arm's whole life,
        which is a different quantity from the detail section's `closed`
        -- that one is today's order count."""
        rows = daily_digest.scoreboard_section(
            [self.arm(closed_dates=7)], today="2026-12-21"
        )
        self.assertIn("closed 7 day(s) to date", "\n".join(rows))

    def test_a_four_digit_closed_day_count_still_fits(self):
        rows = daily_digest.scoreboard_section(
            [self.arm(closed_dates=1234)], today="2026-12-21"
        )
        self.assertIn("closed 1234 day(s) to date", "\n".join(rows))
        self.assertEqual([r for r in rows if len(r) > daily_digest.WIDTH], [])

    def test_an_unconfigured_collector_says_so_rather_than_looking_complete(self):
        """A collector that was never told about its peers used to render
        a single clean row and nothing else -- a complete-looking digest
        with a whole live arm silently absent from it, which is the
        explicit anti-goal of this email."""
        rows = daily_digest.scoreboard_section(
            [self.arm(), {"peers_unconfigured": True}], today="2026-12-21"
        )
        out = "\n".join(rows)
        self.assertIn("ROBOFOLIO_PEER_ARMS", out)
        self.assertIn("PEERS NOT CONFIGURED", out)

    def test_an_unconfigured_collector_is_not_worded_as_a_dead_peer(self):
        # "not configured" is a setup error the operator fixes in
        # ~/.env.<arm>; "unreachable" is a box that stopped answering.
        # Reading the first as the second sends the reader to the wrong
        # machine.
        rows = daily_digest.scoreboard_section(
            [self.arm(), {"peers_unconfigured": True}], today="2026-12-21"
        )
        self.assertNotIn("unreachable", "\n".join(rows))

    def test_the_unconfigured_marker_is_not_counted_as_an_arm(self):
        # It is a note about the list, not a row in it -- counting it
        # would overstate how many arms this mail actually covers, which
        # is the same lie in the other direction.
        rows = daily_digest.scoreboard_section(
            [self.arm(), {"peers_unconfigured": True}], today="2026-12-21"
        )
        self.assertIn("ARMS (1)", "\n".join(rows))

    def test_a_configured_collector_carries_no_setup_warning(self):
        rows = daily_digest.scoreboard_section([self.arm()], today="2026-12-21")
        self.assertNotIn("PEER_ARMS", "\n".join(rows))

    def test_the_setup_warning_fits_the_column_budget(self):
        rows = daily_digest.scoreboard_section(
            [self.arm(), {"peers_unconfigured": True}], today="2026-12-21"
        )
        self.assertEqual([r for r in rows if len(r) > daily_digest.WIDTH], [])

    def test_the_scoreboard_states_what_since_is_measured_against(self):
        rows = daily_digest.scoreboard_section([self.arm()], today="2026-12-21")
        self.assertTrue(any("allocation" in r for r in rows))

    def test_a_supervisor_row_fits_the_column_budget(self):
        rows = daily_digest.scoreboard_section(
            [self.arm(supervisor_outcome="fail", supervisor_fails="24/24")],
            today="2026-12-21",
        )
        self.assertEqual([r for r in rows if len(r) > daily_digest.WIDTH], [])

    def test_four_arms_with_six_figure_equities_fit_the_column_budget(self):
        four_big_arms = [
            self.arm(book="signal", equity="103589.15", allocation="100000"),
            self.arm(book="quant", equity="108234.50", allocation="110000"),
            self.arm(book="momentum", equity="97654.32", allocation="100000"),
            self.arm(book="swingx", equity="102345.67", allocation="100000"),
        ]
        rows = daily_digest.scoreboard_section(four_big_arms, today="2026-12-21")
        out = "\n".join(rows)

        # Every row is deliberately sliced to `WIDTH` as a last-resort
        # defence, which makes "no row exceeds WIDTH" true by
        # construction and unable to catch the real failure mode: that
        # same slice silently cutting a percentage's trailing digit or
        # its "%" sign off a row that was already too long. So the
        # content itself -- the equity figure and the full percentage,
        # not just the row's bare existence -- has to survive intact.
        for arm in four_big_arms:
            equity = Decimal(arm["equity"])
            pct = (equity / Decimal(arm["allocation"]) - 1) * 100
            self.assertIn(f"{equity:,.2f}", out, f"{arm['book']}: equity truncated")
            self.assertIn(f"{abs(pct):.2f}%", out, f"{arm['book']}: percentage truncated")

        self.assertEqual([r for r in rows if len(r) > daily_digest.WIDTH], [])


class TestArmsAlarm(unittest.TestCase):
    """The subject-line phrase -- the only part of this mail read every
    day, so a stale or unreachable arm has to show there.
    """

    def arm(self, **kw):
        base = dict(
            book="signal", allocation="100000", equity="103589.15",
            uninvested="12000", positions=3, run_date="2026-12-21",
            status="ok", halted=False, closed_dates=2, marked_on="2026-12-21",
        )
        base.update(kw)
        return base

    def test_a_healthy_day_raises_no_alarm(self):
        self.assertEqual(daily_digest.arms_alarm([self.arm()], today="2026-12-21"), "")

    def test_a_holiday_gap_is_not_an_alarm(self):
        # 2026-12-25 is a market holiday; an arm marked on the trading
        # day before it (the 24th) and not since is exactly the case
        # arm_summary's `marked_on` exists to carry forward without
        # crying STALE on every holiday.
        holiday_arm = self.arm(marked_on="2026-12-24")
        self.assertEqual(daily_digest.arms_alarm([holiday_arm], today="2026-12-25"), "")

    def test_a_missed_trading_day_is_an_alarm(self):
        # 2026-12-18 was a Friday the market was open. An arm last marked
        # the 17th and still unmarked on Monday the 21st missed it -- a
        # dead or stuck box, not a holiday.
        stale_arm = self.arm(marked_on="2026-12-17")
        alarm = daily_digest.arms_alarm([stale_arm], today="2026-12-21")
        self.assertIn("1 ARM(S) STALE", alarm)

    def test_an_unreachable_arm_is_also_an_alarm(self):
        alarm = daily_digest.arms_alarm(
            [self.arm(), {"book": "quant", "unreachable": True}], today="2026-12-21"
        )
        self.assertIn("1 ARM(S) STALE", alarm)

    def test_a_never_marked_arm_is_also_an_alarm(self):
        never = self.arm(equity=None, marked_on=None)
        alarm = daily_digest.arms_alarm([never], today="2026-12-21")
        self.assertIn("1 ARM(S) STALE", alarm)

    def test_a_degraded_arm_marks_the_subject(self):
        """A degraded run still writes its mark, so the stale/unreachable
        test cannot see it -- but the arm it describes is exactly as
        untrustworthy at face value, and for a peer nothing else in this
        mail says so."""
        alarm = daily_digest.arms_alarm(
            [self.arm(status="degraded")], today="2026-12-21"
        )
        self.assertIn("1 ARM(S) DEGRADED", alarm)

    def test_a_degraded_arm_is_not_miscounted_as_stale(self):
        # Different words because they send the reader to different
        # evidence: a stale arm did not report, a degraded one reported
        # that its own run went wrong.
        alarm = daily_digest.arms_alarm(
            [self.arm(status="degraded")], today="2026-12-21"
        )
        self.assertNotIn("STALE", alarm)

    def test_a_skipped_arm_is_not_an_alarm(self):
        # Every arm reports status "skipped" on a non-trading day, and
        # an alarm on every holiday is the cried-wolf failure this
        # project already names.
        self.assertEqual(
            daily_digest.arms_alarm([self.arm(status="skipped")], today="2026-12-21"),
            "",
        )

    def test_a_mark_dated_in_the_future_does_not_raise(self):
        # `_plausible_arm` only checks that `marked_on` *parses*, so a
        # peer reporting "9999-12-31" passed it and then raised
        # OverflowError on `date.fromisoformat(...) + timedelta(days=1)`
        # -- escaping main() entirely, which meant no email and no
        # digest.log line at all, the one outcome worse than a gap.
        alarm = daily_digest.arms_alarm(
            [self.arm(marked_on="9999-12-31")], today="2026-12-21"
        )
        self.assertEqual(alarm, "")

    def test_a_mark_dated_today_or_later_cannot_have_missed_a_day(self):
        for marked_on in ("2026-12-21", "2026-12-22", "9999-12-31"):
            with self.subTest(marked_on=marked_on):
                self.assertFalse(
                    daily_digest._missed_a_trading_day(marked_on, "2026-12-21")
                )

    def test_an_unconfigured_collector_marks_the_subject(self):
        """Nothing in this repo sets ROBOFOLIO_PEER_ARMS -- it lives in
        ~/.env.<arm>, outside git -- so an unconfigured collector is the
        default state of a freshly deployed box, and its subject must
        not read as a clean single-arm day."""
        alarm = daily_digest.arms_alarm(
            [self.arm(), {"peers_unconfigured": True}], today="2026-12-21"
        )
        self.assertIn("PEERS UNSET", alarm)

    def test_the_unconfigured_marker_is_not_counted_as_a_stale_arm(self):
        # Two different things, named separately: an arm that cannot be
        # trusted, and arms that are not in this mail at all.
        alarm = daily_digest.arms_alarm(
            [self.arm(), {"peers_unconfigured": True}], today="2026-12-21"
        )
        self.assertNotIn("ARM(S) STALE", alarm)

    def test_an_unconfigured_collector_with_a_stale_arm_says_both(self):
        alarm = daily_digest.arms_alarm(
            [self.arm(marked_on="2026-12-17"), {"peers_unconfigured": True}],
            today="2026-12-21",
        )
        self.assertIn("PEERS UNSET", alarm)
        self.assertIn("1 ARM(S) STALE", alarm)

    def test_a_supervisor_failure_marks_the_subject(self):
        """The conids check is the project's own stated highest-value
        check, and a peer's FAIL used to reach no email at all -- the gap
        this field exists to close."""
        alarm = daily_digest.arms_alarm(
            [self.arm(supervisor_outcome="fail", supervisor_fails="1/24")],
            today="2026-12-21",
        )
        self.assertIn("1 ARM(S) SUPERVISOR FAIL", alarm)

    def test_a_supervisor_warning_does_not_mark_the_subject(self):
        # Measured on the live quant box's last 30 passes: 24 came back
        # warn, only 6 fail -- and it is not episodic. check_drawdown
        # warns at half its limit, and that book sits above half, so the
        # warning is standing for the foreseeable future. Alarming on
        # warn would put a marker in the subject on essentially every
        # day; this bucket must only count a real fail.
        alarm = daily_digest.arms_alarm(
            [self.arm(supervisor_outcome="warn", supervisor_fails="1/24")],
            today="2026-12-21",
        )
        self.assertNotIn("SUPERVISOR", alarm)

    def test_a_supervisor_failure_is_not_miscounted_as_stale_or_degraded(self):
        alarm = daily_digest.arms_alarm(
            [self.arm(supervisor_outcome="fail", supervisor_fails="1/24")],
            today="2026-12-21",
        )
        self.assertNotIn("STALE", alarm)
        self.assertNotIn("DEGRADED", alarm)

    def test_a_stale_or_unreachable_arm_marks_the_subject(self):
        """The subject is the only part read every day."""
        healthy = self.arm()
        stale = self.arm(book="quant", marked_on="2026-12-17")
        unreachable = {"book": "momentum", "unreachable": True}

        self.assertEqual(daily_digest.arms_alarm([healthy], today="2026-12-21"), "")
        alarm = daily_digest.arms_alarm(
            [healthy, stale, unreachable], today="2026-12-21"
        )
        self.assertIn("2 ARM(S) STALE", alarm)


class TestSendDigest(unittest.TestCase):
    """The second line of defence: a bad peer field was the first thing
    that could take the whole mail down (finding 2); this is the guard
    against the *next* one, whatever it turns out to be, because the
    fix for one cause only ever covers that one cause.
    """

    def args(self, **overrides):
        summary = daily_digest.summarise_run([])
        summary["lines"] = []
        base = dict(
            now_et=datetime(2026, 12, 21, 16, 15, tzinfo=timezone.utc),
            cfg=SimpleNamespace(
                book="signal", allocation_usd=Decimal("10000"),
                drawdown_limit=Decimal("0.10"), take_profit=Decimal("0.05"),
                account_id="DUR1",
            ),
            date_stamp="2026-12-21",
            summary=summary,
            state={
                "equity": None, "cash": None, "stock": None, "high_water": None,
                "total": None, "unrealised": None, "positions": None, "reconciled": None,
            },
            trades=[], trade_count=0, probes=[], checks=["  all ok across 1 pass(es)"],
            arms=[{
                "book": "signal", "allocation": "10000", "equity": None,
                "uninvested": None, "positions": None, "run_date": None,
                "status": None, "halted": False, "closed_dates": 0, "marked_on": None,
            }],
            label=" signal", alarm="", headline="equity unknown",
        )
        base.update(overrides)
        return base

    def test_a_rendering_bug_still_sends_a_mail_that_says_so(self):
        """A digest that raises sends nothing, which is worse than a
        mail that says it broke."""
        def boom(*a, **k):
            raise ValueError("boom: forced for the test")

        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body))
            return True

        lines, sent = daily_digest.send_digest(
            **self.args(), build=boom, sender=capture
        )

        self.assertTrue(sent)
        self.assertEqual(len(sent_calls), 1)
        subject, body = sent_calls[0]
        # The subject is the only part read every day -- a failure has
        # to show there, not only in a body nobody opens because the
        # subject looked routine.
        self.assertIn("FAILED", subject)
        self.assertIn("boom", subject)
        self.assertTrue(lines)

    def test_a_failed_send_does_not_raise_either(self):
        def boom(*a, **k):
            raise ValueError("boom")

        try:
            lines, sent = daily_digest.send_digest(
                **self.args(), build=boom, sender=lambda *a, **k: False
            )
        except Exception as exc:  # pragma: no cover - the failure this pins down
            self.fail(f"send_digest raised {exc!r} instead of degrading")

        self.assertFalse(sent)

    def test_a_working_build_sends_normally_without_the_failure_marker(self):
        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body, html))
            return True

        lines, sent = daily_digest.send_digest(**self.args(), sender=capture)

        self.assertTrue(sent)
        self.assertGreater(len(lines), 1)
        subject = sent_calls[0][0]
        self.assertNotIn("FAILED", subject)

    def test_the_arms_warning_is_derived_here_rather_than_passed_in(self):
        """`arms_alarm` ran in `main`, ahead of this call and therefore
        outside the guard that took three rounds to settle."""
        stale = dict(self.args()["arms"][0], marked_on="2026-12-17")

        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body))
            return True

        daily_digest.send_digest(**self.args(arms=[stale]), sender=capture)

        self.assertIn("1 ARM(S) STALE", sent_calls[0][0])

    def test_an_arms_list_that_cannot_be_read_still_sends_a_mail(self):
        # Outside the guard, anything arms_alarm raised escaped main()
        # and cost the whole mail *and* the digest.log line the dead-man
        # reads -- so the operator got neither an email nor an alert
        # about its absence. Inside it, the same failure mails.
        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body))
            return True

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            daily_digest.send_digest(**self.args(arms=[None]), sender=capture)

        self.assertEqual(len(sent_calls), 1)
        self.assertIn("FAILED", sent_calls[0][0])
        self.assertIn("digest for 2026-12-21:", out.getvalue())

    def test_the_check_alarm_survives_a_phone_preview(self):
        """Measured with the arms warning placed first: `CHECK(S) FAILED`
        began at character 47, outside the ~40 characters of subject a
        phone shows in a preview. The check alarm is the pre-existing
        one and the one a filter already watches for, so it goes first.
        """
        stale = dict(self.args()["arms"][0], marked_on="2026-12-17")

        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body))
            return True

        daily_digest.send_digest(
            **self.args(arms=[stale], alarm="1 CHECK(S) FAILED · "),
            sender=capture,
        )

        subject = sent_calls[0][0]
        # Both markers still present -- the fix is the order, not
        # dropping one of them.
        self.assertIn("ARM(S) STALE", subject)
        self.assertLess(subject.index("CHECK(S) FAILED"), 40, subject)

    def test_a_huge_multiline_exception_still_produces_one_bounded_subject(self):
        # "the subject is one line" is a real invariant even though
        # nothing here enforces a mail header line length -- it can
        # render oddly in a client, and a future line-based consumer of
        # digest.log would break on an embedded newline. An exception's
        # str() has no length limit of its own.
        def boom(*a, **k):
            raise ValueError("\n".join(f"line {i}" for i in range(2000)))

        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body))
            return True

        lines, sent = daily_digest.send_digest(
            **self.args(), build=boom, sender=capture
        )

        self.assertTrue(sent)
        subject = sent_calls[0][0]
        self.assertNotIn("\n", subject)
        # Generous relative to any sane cap -- the point is "bounded",
        # not pinned to one exact number that would make this test as
        # brittle as the bug it is guarding against.
        self.assertLess(len(subject), 300)
        self.assertIn("FAILED", subject)

    def test_a_system_exit_during_assembly_still_sends_and_still_propagates(self):
        # The docstring promises "anything from here to the send"; a
        # guard that only catches Exception leaves SystemExit able to
        # walk straight out with no mail sent -- the exact gap this
        # function exists to close, just for a narrower class. The fix
        # must not simply swallow it either: SystemExit's own semantics
        # (the process actually exiting) have to survive.
        def boom(*a, **k):
            raise SystemExit(3)

        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body))
            return True

        with self.assertRaises(SystemExit):
            daily_digest.send_digest(**self.args(), build=boom, sender=capture)

        self.assertEqual(len(sent_calls), 1)
        self.assertIn("FAILED", sent_calls[0][0])

    def test_a_system_exit_still_logs_before_propagating(self):
        # `main()`'s print is what a later task's dead-man reads from
        # digest.log to decide whether the digest ran. On this path it
        # did -- a fallback mail actually went out -- so the log has to
        # say so before the exception leaves `send_digest`, or the
        # operator gets the FAILED-TO-RENDER mail *and* a dead-man alert
        # claiming nothing ran at all, which is false: the process did
        # its work.
        def boom(*a, **k):
            raise SystemExit(3)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                daily_digest.send_digest(
                    **self.args(), build=boom, sender=lambda *a, **k: True
                )

        printed = out.getvalue()
        self.assertIn("digest for 2026-12-21:", printed)
        self.assertIn("sent=True", printed)

    def test_the_fallback_body_carries_the_exception_across_multiple_lines(self):
        # Round 2 left the body at one line -- "  could not render:
        # ValueError:" -- which ran out of room before any of the
        # actual message appeared, and never said FAILED at all (only
        # the subject did). The body is decoration without the content
        # a reader who opens the mail is there to act on.
        message = "x" * 300
        def boom(*a, **k):
            raise ValueError(message)

        sent_calls = []
        def capture(subject, body, html=None):
            sent_calls.append((subject, body))
            return True

        daily_digest.send_digest(**self.args(), build=boom, sender=capture)

        body = sent_calls[0][1]
        lines = body.splitlines()
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertLessEqual(len(line), daily_digest.WIDTH)
        self.assertIn("FAILED", body)
        # The capped exception text itself, not just a label naming it.
        self.assertIn("x" * 20, body)
