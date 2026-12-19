"""Tests for the quant book's decision logic.

The module is pure, so these are plain values in and actions out. The
cases worth having are the ones where a wrong answer would be invisible
in production: a name excluded for the right reason versus the wrong
one, and the ordering rules that decide which of two competing exits is
recorded.
"""

import datetime
import unittest
from decimal import Decimal

from runner import quant, sectors
from runner.bars import Bar
from runner.book import Book, Position
from runner.config import Config

TODAY = datetime.date(2026, 11, 20)


def cfg(**overrides) -> Config:
    base = dict(
        account_id="U1",
        allocation_usd=Decimal("40000"),
        per_position_usd=Decimal("2000"),
        max_positions=20,
        drawdown_limit=Decimal("0.10"),
        gateway_base="https://localhost:5000/v1/api",
        signals_base="https://api.stock.ryanxu.dev",
        db_path=":memory:",
        dry_run=True,
        limit_slippage=Decimal("0.002"),
        entry_support_band=Decimal("0.025"),
        min_share_price=Decimal("20"),
        take_profit=Decimal("0.05"),
        max_hold_days=90,
        healthcheck_url=None,
        finnhub_key=None,
    )
    base.update(overrides)
    return Config(**base)


def series(closes: list[str], volume: int = 1_000_000, pad: int = 20) -> list[Bar]:
    """Bars ending in `closes`, padded with flat history before them.

    The padding is not decoration: `median_dollar_volume` refuses to
    judge liquidity from fewer than half of `quant_liquidity_window`
    sessions, so a fixture with six bars is excluded from the ranking
    for want of history rather than for the reason under test. Every
    case here wants a name that is eligible *except* for the one thing
    it is probing.
    """
    values = [closes[0]] * pad + list(closes)
    start = datetime.date(2026, 1, 5)
    return [
        Bar(date=(start + datetime.timedelta(days=index)).isoformat(),
            open=Decimal(value), high=Decimal(value), low=Decimal(value),
            close=Decimal(value), volume=volume)
        for index, value in enumerate(values)
    ]


class TestLookbackReturn(unittest.TestCase):
    def test_measures_over_the_requested_window(self):
        bars = series(["100", "101", "102", "103", "104", "110"])
        self.assertEqual(quant.lookback_return(bars, 5), Decimal("0.1"))

    def test_too_little_history_is_none_not_zero(self):
        # Zero would place the name mid-cross-section and make it
        # eligible to be bought on a return that was never measured.
        self.assertIsNone(quant.lookback_return(series(["100", "101"], pad=0), 5))

    def test_a_zero_start_price_is_none_rather_than_a_division(self):
        bars = series(["0", "1", "2", "3", "4", "5"], pad=0)
        self.assertIsNone(quant.lookback_return(bars, 5))


class TestLiquidity(unittest.TestCase):
    def test_median_ignores_a_single_block_print(self):
        bars = series(["100"] * 20, volume=10)
        bars[-1] = Bar(bars[-1].date, Decimal(100), Decimal(100), Decimal(100),
                       Decimal(100), 100_000_000)
        # One huge day must not qualify a name trading 10 shares.
        self.assertEqual(quant.median_dollar_volume(bars, 20), Decimal("1000"))

    def test_too_few_sessions_is_none(self):
        self.assertIsNone(quant.median_dollar_volume(series(["100"] * 3, pad=0), 20))


class TestRank(unittest.TestCase):
    def _universe(self, count: int, sector: str) -> tuple[dict, dict]:
        bars, labels = {}, {}
        for index in range(count):
            symbol = f"S{index:02d}"
            # Each name falls by a different amount over the window.
            end = 100 - index
            bars[symbol] = series(["100", "100", "100", "100", "100", str(end)])
            labels[symbol] = sector
        return bars, labels

    def test_sorts_worst_sector_relative_return_first(self):
        bars, labels = self._universe(10, "software-it")
        ranked = quant.rank(bars, labels, cfg())
        self.assertEqual(ranked[0].symbol, "S09")  # fell the most
        self.assertEqual(ranked[-1].symbol, "S00")

    def test_a_sector_falling_together_produces_no_outliers(self):
        # Every name down 10%: sector-relative scores are all zero, so
        # a market-wide or sector-wide fall generates no signal. This is
        # the whole point of the neutralisation.
        bars, labels = {}, {}
        for index in range(10):
            symbol = f"S{index:02d}"
            bars[symbol] = series(["100", "100", "100", "100", "100", "90"])
            labels[symbol] = "banks-credit"
        ranked = quant.rank(bars, labels, cfg())
        self.assertEqual({c.score for c in ranked}, {Decimal(0)})

    def test_unlabelled_names_are_excluded(self):
        bars, labels = self._universe(10, "retail")
        bars["NOLABEL"] = series(["100", "100", "100", "100", "100", "50"])
        ranked = quant.rank(bars, labels, cfg())
        self.assertNotIn("NOLABEL", [c.symbol for c in ranked])

    def test_a_sector_below_the_peer_minimum_is_excluded(self):
        bars, labels = self._universe(10, "utilities")
        bars["LONE"] = series(["100", "100", "100", "100", "100", "50"])
        labels["LONE"] = "petroleum-refining"
        ranked = quant.rank(bars, labels, cfg())
        # LONE fell the most in absolute terms, and would top the
        # ranking if a group of one were neutralised against itself.
        self.assertNotIn("LONE", [c.symbol for c in ranked])

    def test_illiquid_names_are_excluded_however_far_they_fell(self):
        bars, labels = self._universe(10, "machinery")
        bars["THIN"] = series(["100"] * 5 + ["10"], volume=5)
        labels["THIN"] = "machinery"
        ranked = quant.rank(bars, labels, cfg())
        self.assertNotIn("THIN", [c.symbol for c in ranked])

    def test_the_price_floor_still_applies(self):
        bars, labels = self._universe(10, "chemicals")
        bars["CHEAP"] = series(["15", "15", "15", "15", "15", "5"])
        labels["CHEAP"] = "chemicals"
        ranked = quant.rank(bars, labels, cfg())
        self.assertNotIn("CHEAP", [c.symbol for c in ranked])

    def test_ordering_is_deterministic_on_ties(self):
        bars, labels = {}, {}
        for symbol in ("ZZZ", "AAA", "MMM"):
            bars[symbol] = series(["100", "100", "100", "100", "100", "95"])
            labels[symbol] = "retail"
        for index in range(8):
            bars[f"F{index}"] = series(["100"] * 5 + ["95"])
            labels[f"F{index}"] = "retail"
        first = [c.symbol for c in quant.rank(bars, labels, cfg())]
        second = [c.symbol for c in quant.rank(dict(reversed(list(bars.items()))),
                                               labels, cfg())]
        self.assertEqual(first, second)


class TestExits(unittest.TestCase):
    def _held(self, symbol: str, entry: str, opened: str) -> Book:
        return Book(
            uninvested=Decimal("1000"),
            positions=(Position(symbol, 10, Decimal(entry), None, opened),)
        )

    def test_stop_fires_below_the_floor(self):
        bk = self._held("AAA", "100", "2026-11-19")
        actions = quant.exits(bk, {"AAA": Decimal("84")}, cfg(), TODAY)
        self.assertEqual(actions[0].kind, "close")
        self.assertIn("stop", actions[0].reason)

    def test_holding_period_fires_at_the_limit(self):
        bk = self._held("AAA", "100", "2026-11-10")
        actions = quant.exits(bk, {"AAA": Decimal("100")}, cfg(), TODAY)
        self.assertEqual(actions[0].kind, "close")
        self.assertIn("holding period", actions[0].reason)

    def test_a_gap_through_both_records_the_stop(self):
        # Matured and gapped through the stop on the same day. Getting
        # out matters more than the label, but the label must be the
        # one that explains the loss.
        bk = self._held("AAA", "100", "2026-11-01")
        actions = quant.exits(bk, {"AAA": Decimal("50")}, cfg(), TODAY)
        self.assertEqual(len(actions), 1)
        self.assertIn("stop", actions[0].reason)

    def test_an_unpriced_holding_produces_no_action(self):
        bk = self._held("AAA", "100", "2026-11-01")
        self.assertEqual(quant.exits(bk, {}, cfg(), TODAY), [])

    def test_a_young_in_the_money_position_is_left_alone(self):
        bk = self._held("AAA", "100", "2026-11-19")
        self.assertEqual(quant.exits(bk, {"AAA": Decimal("103")}, cfg(), TODAY), [])


class TestEntries(unittest.TestCase):
    def _candidates(self, count: int) -> list[quant.Candidate]:
        return [
            quant.Candidate(f"C{index:02d}", Decimal(f"-0.{90 - index}"),
                            Decimal("-0.1"), Decimal("100"), "retail")
            for index in range(count)
        ]

    def _prices(self, count: int) -> dict:
        return {f"C{index:02d}": Decimal("100") for index in range(count)}

    def test_fills_up_to_the_position_cap(self):
        actions = quant.entries(Book(Decimal("100000"), ()), self._candidates(30),
                                cfg(max_positions=20), self._prices(30))
        self.assertEqual(len(actions), 20)
        self.assertEqual(actions[0].symbol, "C00")

    def test_a_full_book_opens_nothing(self):
        positions = tuple(
            Position(f"H{index:02d}", 1, Decimal("100"), None, "2026-11-19")
            for index in range(20)
        )
        actions = quant.entries(Book(Decimal("100000"), positions),
                                self._candidates(5), cfg(max_positions=20),
                                self._prices(5))
        self.assertEqual(actions, [])

    def test_exiting_positions_free_their_slots(self):
        positions = tuple(
            Position(f"H{index:02d}", 1, Decimal("100"), None, "2026-11-19")
            for index in range(20)
        )
        closing = [f"H{index:02d}" for index in range(5)]
        actions = quant.entries(Book(Decimal("100000"), positions),
                                self._candidates(10), cfg(max_positions=20),
                                self._prices(10), closing)
        self.assertEqual(len(actions), 5)

    def test_a_name_being_sold_today_is_not_bought_back(self):
        positions = (Position("C00", 1, Decimal("100"), None, "2026-11-01"),)
        actions = quant.entries(Book(Decimal("100000"), positions),
                                self._candidates(3), cfg(max_positions=20),
                                self._prices(3), ["C00"])
        self.assertNotIn("C00", [a.symbol for a in actions])

    def test_already_held_names_are_skipped(self):
        positions = (Position("C00", 1, Decimal("100"), None, "2026-11-19"),)
        actions = quant.entries(Book(Decimal("100000"), positions),
                                self._candidates(3), cfg(max_positions=20),
                                self._prices(3))
        self.assertNotIn("C00", [a.symbol for a in actions])

    def test_the_limit_comes_from_the_live_price_not_the_ranking_close(self):
        # The candidate's `price` is the settled close the ranking used.
        # Orders must be priced from the live quote instead, or the book
        # places limits against yesterday's market -- the failure that
        # kept the signal book from ever filling.
        candidates = self._candidates(1)
        actions = quant.entries(Book(Decimal("100000"), ()), candidates, cfg(),
                                {"C00": Decimal("50")})
        self.assertLess(actions[0].limit_price, Decimal("60"))
        self.assertEqual(candidates[0].price, Decimal("100"))

    def test_a_candidate_with_no_live_price_is_skipped(self):
        actions = quant.entries(Book(Decimal("100000"), ()), self._candidates(3),
                                cfg(), {"C01": Decimal("100")})
        self.assertEqual([a.symbol for a in actions], ["C01"])

    def test_a_live_gap_below_the_cost_floor_is_skipped(self):
        actions = quant.entries(Book(Decimal("100000"), ()), self._candidates(1),
                                cfg(), {"C00": Decimal("5")})
        self.assertEqual(actions, [])

    def test_the_limit_is_above_the_live_price(self):
        actions = quant.entries(Book(Decimal("100000"), ()), self._candidates(1), cfg(),
                                self._prices(1))
        self.assertGreater(actions[0].limit_price, Decimal("100"))

    def test_opens_never_spend_more_than_uninvested_cash(self):
        # Reproduces 2026-12-14: a mass rollover closes most of the book
        # for its holding-period exit, but the closes' proceeds are not
        # credited this run -- same rule as the signal book -- so the
        # reopens must stay inside the small balance actually on hand,
        # not the full per-position allocation times the number of slots.
        actions = quant.entries(
            Book(Decimal("1888.46"), ()), self._candidates(19),
            cfg(max_positions=20, per_position_usd=Decimal("5000")),
            self._prices(19),
        )
        spent = sum(a.limit_price * a.quantity for a in actions)
        self.assertLessEqual(spent, Decimal("1888.46"))

    def test_a_later_candidate_is_skipped_once_cash_runs_out(self):
        actions = quant.entries(
            Book(Decimal("150"), ()), self._candidates(3),
            cfg(max_positions=20, per_position_usd=Decimal("200")),
            self._prices(3),
        )
        # Each candidate costs ~$100.20 (one share, priced through the
        # quote), so the $150 balance fits exactly one.
        self.assertEqual([a.symbol for a in actions], ["C00"])


class TestDecideAll(unittest.TestCase):
    def test_exits_come_before_entries(self):
        bars, labels = {}, {}
        for index in range(10):
            symbol = f"S{index:02d}"
            bars[symbol] = series(["100", "100", "100", "100", "100", str(100 - index)])
            labels[symbol] = "software-it"
        bk = Book(Decimal("50000"),
                  (Position("S00", 10, Decimal("100"), None, "2026-11-01"),))
        prices = {symbol: bars_[-1].close for symbol, bars_ in bars.items()}
        actions, candidates, used = quant.decide_all(
            bk, bars, labels, cfg(), TODAY, prices.get
        )
        self.assertEqual(actions[0].kind, "close")
        self.assertTrue(any(a.kind == "open" for a in actions))
        self.assertTrue(candidates)

    def test_only_held_and_shortlisted_names_are_quoted(self):
        # 435 live calls to price 20 orders is the thing this avoids.
        bars, labels = {}, {}
        for index in range(200):
            symbol = f"S{index:03d}"
            bars[symbol] = series(["100"] * 5 + [str(100 - index % 50)])
            labels[symbol] = "software-it"
        asked: list[str] = []

        def quote(symbol: str):
            asked.append(symbol)
            return Decimal("100")

        quant.decide_all(Book(Decimal("50000"), ()), bars, labels,
                         cfg(max_positions=20), TODAY, quote)
        self.assertLessEqual(len(asked), 20 * quant.SHORTLIST_FACTOR)
        self.assertLess(len(asked), len(bars))

    def test_held_names_are_always_quoted_even_outside_the_shortlist(self):
        bars, labels = {}, {}
        for index in range(60):
            symbol = f"S{index:02d}"
            bars[symbol] = series(["100"] * 5 + [str(100 - index)])
            labels[symbol] = "retail"
        # S00 fell least, so it sits at the far end of the ranking.
        bk = Book(Decimal("50000"),
                  (Position("S00", 10, Decimal("100"), None, "2026-11-01"),))
        asked: list[str] = []

        def quote(symbol: str):
            asked.append(symbol)
            return Decimal("100")

        quant.decide_all(bk, bars, labels, cfg(max_positions=5), TODAY, quote)
        self.assertIn("S00", asked)

    def test_the_quote_target_count_is_the_denominator_for_the_log(self):
        # `quoted N` on its own counts successes, so 73-of-73 and
        # 73-of-80 read identically and a rate-limited session looks
        # like a smaller book rather than an error. The caller logs
        # `quoted N of M`, and M comes from here so the shortlist rule
        # is not written down twice.
        bars, labels = {}, {}
        for index in range(100):
            symbol = f"S{index:03d}"
            bars[symbol] = series(["100"] * 5 + [str(100 - index % 50)])
            labels[symbol] = "software-it"
        # Two held names, deliberately the ones that fell least so they
        # sit outside the shortlist and have to be added to it.
        bk = Book(Decimal("50000"),
                  (Position("S000", 10, Decimal("100"), None, "2026-11-01"),
                   Position("S050", 10, Decimal("100"), None, "2026-11-01")))
        asked: list[str] = []

        def quote(symbol: str):
            asked.append(symbol)
            # Every third name comes back empty, as a rate-limited
            # quote does.
            return None if len(asked) % 3 == 0 else Decimal("100")

        _actions, candidates, prices = quant.decide_all(
            bk, bars, labels, cfg(max_positions=20), TODAY, quote
        )
        targets = quant.quote_targets(bk, candidates, cfg(max_positions=20))
        self.assertEqual(len(targets), len(asked))
        self.assertLess(len(prices), len(targets))
        self.assertIn("S000", targets)
        self.assertIn("S050", targets)

    def test_quote_targets_counts_a_held_shortlisted_name_once(self):
        # The sets overlap: a held name that is still falling appears in
        # both. Counting it twice would make M exceed the calls actually
        # made and invent a dropped quote every session.
        bars, labels = {}, {}
        for index in range(30):
            symbol = f"S{index:02d}"
            bars[symbol] = series(["100"] * 5 + [str(100 - index)])
            labels[symbol] = "retail"
        # S29 fell the most, so it heads the ranking and is also held.
        bk = Book(Decimal("50000"),
                  (Position("S29", 10, Decimal("100"), None, "2026-11-01"),))
        asked: list[str] = []

        def quote(symbol: str):
            asked.append(symbol)
            return Decimal("100")

        _actions, candidates, _prices = quant.decide_all(
            bk, bars, labels, cfg(max_positions=5), TODAY, quote
        )
        targets = quant.quote_targets(bk, candidates, cfg(max_positions=5))
        self.assertEqual(len(targets), len(set(targets)))
        self.assertEqual(len(targets), len(asked))

    def test_no_candidates_still_returns_exits(self):
        bk = Book(Decimal("50000"),
                  (Position("GONE", 10, Decimal("100"), None, "2026-11-01"),))
        actions, candidates, used = quant.decide_all(
            bk, {"GONE": series(["100"] * 6)}, {}, cfg(), TODAY,
            {"GONE": Decimal("100")}.get
        )
        self.assertEqual(candidates, [])
        self.assertEqual([a.kind for a in actions], ["close"])


class TestSectorLoader(unittest.TestCase):
    def test_a_missing_file_is_empty_not_an_error(self):
        from pathlib import Path
        self.assertEqual(sectors.load(Path("/nonexistent/sic.json")), {})

    def test_the_real_cache_loads_and_covers_the_universe(self):
        labels = sectors.load()
        if not labels:
            self.skipTest("sector cache not built")
        self.assertGreater(len(labels), 5000)
        self.assertIn("AAPL", labels)


if __name__ == "__main__":
    unittest.main()
