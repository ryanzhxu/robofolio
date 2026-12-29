"""Tests for the quant book's daily run.

The decision logic is tested in `test_quant.py`; these cover the
orchestration -- the gates that must refuse to trade, and the one
end-to-end dry run that proves the pieces are wired to each other.
"""

import dataclasses
import datetime
import sqlite3
import unittest
from decimal import Decimal

from runner import broker, killswitch, run, runquant, store, universe
from runner.bars import Bar
from runner.book import Book, Position
from runner.config import Config
from tests.test_quant import series

TRADING_DAY = datetime.date(2026, 11, 20)   # a Friday
WEEKEND = datetime.date(2026, 11, 21)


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


def universe_bars(count: int) -> dict[str, list[Bar]]:
    """Fake bars for the first `count` names of the real universe.

    Keyed off `universe.UNIVERSE` rather than synthetic tickers, because
    the run iterates that list -- a harness with its own symbol names
    loads zero bars and every assertion then passes or fails for the
    wrong reason.
    """
    return {
        symbol: series(["100"] * 5 + [str(100 - index % 40)])
        for index, symbol in enumerate(universe.UNIVERSE[:count])
    }


class Harness:
    """A Deps with every outward call faked and every call recorded."""

    def __init__(self, bars_by_symbol=None, quote=Decimal("100"), authenticated=True):
        self.conn = store.connect(":memory:")
        store.init_schema(self.conn)
        self.bars_by_symbol = bars_by_symbol if bars_by_symbol is not None else universe_bars(200)
        self.quote_value = quote
        self.orders: list[tuple[str, str, int]] = []
        self.logs: list[str] = []
        self.deps = run.Deps(
            conn=self.conn,
            authenticated=lambda: authenticated,
            accounts=lambda: ["U1"],
            live_positions=lambda: {},
            fills=lambda: [],
            screen=self._signal_only,
            entry=self._signal_only,
            quote=lambda symbol: self.quote_value,
            live_quote=lambda symbol: self.quote_value,
            place_order=self._place,
            bars=lambda symbol: (self.bars_by_symbol.get(symbol, []), "test"),
            log=self.logs.append,
            now=lambda: datetime.datetime(2026, 11, 20, 10, 0),
            sleep=lambda _seconds: None,
        )

    def _signal_only(self, *_a, **_k):
        raise AssertionError("signals dependency used by the quant run")

    def _place(self, symbol, side, quantity, limit_price, ref):
        self.orders.append((symbol, side, quantity))
        return broker.OrderResult(True, "id", quantity, "ok")

    def labels(self):
        return {symbol: "software-it" for symbol in self.bars_by_symbol}

    def close(self) -> None:
        self.conn.close()


class HarnessCase(unittest.TestCase):
    """Closes every harness it builds, so the suite stays warning-free."""

    def _harness(self, *args, **kwargs) -> Harness:
        harness = Harness(*args, **kwargs)
        self.addCleanup(harness.close)
        return harness


class TestGates(HarnessCase):
    def test_a_set_halt_flag_stops_the_run(self):
        harness = self._harness()
        killswitch.trip(harness.conn, "manual")
        outcome = runquant.execute(harness.deps, cfg(), TRADING_DAY)
        self.assertEqual(outcome.status, "halted")
        self.assertEqual(harness.orders, [])

    def test_a_non_trading_day_is_skipped(self):
        harness = self._harness()
        outcome = runquant.execute(harness.deps, cfg(), WEEKEND)
        self.assertEqual(outcome.status, "skipped")

    def test_an_unauthenticated_session_is_degraded(self):
        harness = self._harness(authenticated=False)
        outcome = runquant.execute(harness.deps, cfg(), TRADING_DAY)
        self.assertEqual(outcome.status, "degraded")
        self.assertEqual(harness.orders, [])

    def test_missing_sector_labels_refuse_to_trade(self):
        # Ranking without labels would silently become a non-neutralised
        # strategy, which is a different and measurably worse one.
        harness = self._harness()
        original = runquant.sectors.load
        runquant.sectors.load = lambda *a, **k: {}
        try:
            outcome = runquant.execute(harness.deps, cfg(), TRADING_DAY)
        finally:
            runquant.sectors.load = original
        self.assertEqual(outcome.status, "degraded")
        self.assertIn("sector labels", outcome.detail)
        self.assertEqual(harness.orders, [])

    def test_a_thin_cross_section_opens_nothing(self):
        harness = self._harness(bars_by_symbol=universe_bars(12))
        original = runquant.sectors.load
        runquant.sectors.load = harness.labels
        try:
            outcome = runquant.execute(harness.deps, cfg(), TRADING_DAY)
        finally:
            runquant.sectors.load = original
        self.assertEqual([o for o in harness.orders if o[1] == "BUY"], [])
        self.assertEqual(outcome.status, "degraded")

    def test_a_thin_cross_section_still_exits(self):
        # A bad data day must never trap a position.
        harness = self._harness(bars_by_symbol=universe_bars(12))
        bk = Book(Decimal("40000"),
                  (Position(universe.UNIVERSE[0], 10, Decimal("100"), None, "2026-10-01"),))
        run.save_book(harness.conn, bk)
        original = runquant.sectors.load
        runquant.sectors.load = harness.labels
        try:
            runquant.execute(harness.deps, cfg(dry_run=True), TRADING_DAY)
        finally:
            runquant.sectors.load = original
        self.assertEqual(
            [o for o in harness.orders if o[1] == "SELL"], []
        )  # dry-run places no orders, but the book must record the close
        reloaded = run.load_book(harness.conn, cfg())
        self.assertEqual(reloaded.positions, ())


class TestLateFillsAreSettledBeforeReconciliation(HarnessCase):
    def test_a_close_that_filled_after_the_last_run_does_not_halt_this_one(self):
        harness = self._harness()
        run.save_book(harness.conn, Book(
            Decimal("5000"), (Position("MRNA", 21, Decimal("231.92"), None, "2026-11-10"),)))
        ref = "2026-11-19-quant-MRNA-SELL"
        store.log_fill(harness.conn, "2026-11-19", "MRNA", "SELL", ref, None, "245.64",
                       "245.64", "limit_fallback", 0, "0", "231.92", None)
        deps = dataclasses.replace(harness.deps, fills=lambda: [broker.Trade(
            symbol="MRNA", side="SELL", quantity=Decimal("21"), price=Decimal("245.65"),
            time="20261119-15:23:27", exchange="BATS", commission=Decimal("1.11"),
            order_ref=ref)])
        outcome = runquant.execute(deps, cfg(dry_run=False), TRADING_DAY)
        self.assertNotIn("reconciliation", outcome.detail)
        self.assertNotIn("MRNA", [row[0] for row in store.load_positions(harness.conn)])


class TestDryRun(HarnessCase):
    def _run(self, harness, config):
        original = runquant.sectors.load
        runquant.sectors.load = harness.labels
        try:
            return runquant.execute(harness.deps, config, TRADING_DAY)
        finally:
            runquant.sectors.load = original

    def test_a_clean_dry_run_fills_the_book_to_the_cap(self):
        harness = self._harness()
        outcome = self._run(harness, cfg(max_positions=20))
        self.assertEqual(outcome.status, "ok")
        bk = run.load_book(harness.conn, cfg())
        self.assertEqual(len(bk.positions), 20)
        # Dry-run simulates rather than sending anything to the broker.
        self.assertEqual(harness.orders, [])

    def test_the_run_never_touches_the_signals_service(self):
        # The stubs raise, so reaching them would surface as degraded.
        harness = self._harness()
        outcome = self._run(harness, cfg())
        self.assertEqual(outcome.status, "ok")

    def test_a_breached_drawdown_halts_before_opening_anything(self):
        harness = self._harness(quote=Decimal("50"))
        bk = Book(Decimal("0"),
                  (Position(universe.UNIVERSE[0], 400, Decimal("100"), None, "2026-11-19"),))
        run.save_book(harness.conn, bk)
        # Mark the high-water mark at the entry valuation, then let the
        # quote halve it.
        killswitch.update_high_water_mark(harness.conn, Decimal("40000"))
        outcome = self._run(harness, cfg())
        self.assertEqual(outcome.status, "halted")
        self.assertEqual([o for o in harness.orders if o[1] == "BUY"], [])
        self.assertTrue(killswitch.is_halted(harness.conn))

    def test_the_quant_book_records_its_fills_and_its_run_row(self):
        # The quant book shares `_place_actions`, so this lands for free --
        # but it is the book that flips live first and opens 20 positions
        # in a single session, so "for free" is worth asserting.
        harness = self._harness()
        self._run(harness, cfg(max_positions=20))

        rows = harness.conn.execute(
            "SELECT side, quoted_price, limit_price, fill_price, fill_source,"
            " quantity FROM fills"
        ).fetchall()
        self.assertEqual(len(rows), 20)
        for side, quoted, limit, fill, source, quantity in rows:
            self.assertEqual((side, source), ("BUY", "simulated"))
            self.assertEqual(Decimal(quoted), Decimal("100"))
            self.assertEqual(Decimal(limit), Decimal(fill))
            self.assertGreater(quantity, 0)

        [(status, actions, equity, positions)] = harness.conn.execute(
            "SELECT status, actions_taken, equity, positions FROM runs"
        ).fetchall()
        self.assertEqual((status, actions), ("ok", 20))
        # The harness allocates 40,000, not the box's 100,000.
        self.assertEqual(Decimal(equity), Decimal("40000"))
        self.assertEqual(positions, 0)  # pre-trade mark, as on the signal book

    def test_the_session_line_reports_quotes_as_n_of_m(self):
        # Nothing asserted this format before, which is how the log and
        # HANDOFF's "quoted should be 60" check drifted apart unnoticed
        # for the whole dry-run window. The denominator is what makes the
        # line readable: with an empty book M is the shortlist, and the
        # documented 60 only ever held on the very first session.
        harness = self._harness()
        self._run(harness, cfg(max_positions=20))
        [line] = [one for one in harness.logs if "ranked" in one]
        self.assertIn("quoted 60 of 60", line)

    def test_an_empty_quote_shows_up_as_a_shortfall_in_the_log(self):
        # A rate-limited quote returns None and silently drops a
        # candidate. This is the only place that becomes visible.
        harness = self._harness()
        asked: list[str] = []

        def flaky(symbol):
            asked.append(symbol)
            return None if len(asked) % 4 == 0 else Decimal("100")

        harness.deps = dataclasses.replace(harness.deps, live_quote=flaky)
        self._run(harness, cfg(max_positions=20))
        [line] = [one for one in harness.logs if "ranked" in one]
        self.assertIn("quoted 45 of 60", line)

    def test_bars_failures_are_skipped_not_fatal(self):
        harness = self._harness()
        broken = dict(harness.bars_by_symbol)
        for symbol in list(broken)[:50]:
            broken[symbol] = []
        harness.bars_by_symbol = broken
        outcome = self._run(harness, cfg())
        self.assertEqual(outcome.status, "ok")
        self.assertTrue(any("failed" in line for line in harness.logs))


class TestWiring(unittest.TestCase):
    def test_the_production_wiring_blocks_signal_dependencies(self):
        conn = sqlite3.connect(":memory:")
        deps = runquant._wire(conn, cfg())
        with self.assertRaises(AssertionError):
            deps.screen()
        with self.assertRaises(AssertionError):
            deps.entry("AAPL")
        self.assertIsNotNone(deps.bars)
        conn.close()


if __name__ == "__main__":
    unittest.main()
