"""Tests for the end-of-day digest, specifically its trade list.

The digest had no tests at all: it was a log-tailer whose only consumer was
a human reading mail, and it was written after the suite. The trade list is
different -- it is the one part of the mail that makes a *claim about the
account* rather than quoting a log back, so a silent failure here reads as
"we did not trade today" when the truth may be "we could not tell". Those
two must never look alike, which is what most of this file pins down.
"""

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

    def lines(self, book="", **overrides):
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
            checks,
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
