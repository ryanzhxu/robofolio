"""Tests for the daily run orchestration.

Nothing here touches the network, a real gateway, or the real clock. Every
outward call reaches the run through `run.Deps`, so each test builds a
`World` -- plain mutable data standing in for the screener, the gateway and
the broker -- and asserts on what the run actually did to it and to SQLite,
not on how many times a mock was called.
"""

import ast
import contextlib
import datetime
import io
import os
import pathlib
import re
import tempfile
import types
import unittest
from dataclasses import replace
from dataclasses import dataclass
from decimal import Decimal
from unittest import mock

from runner import broker, calendar, config, decide, killswitch, run, store
from runner.broker import OrderResult
from runner.signals import EntrySignal
from tests.support import FailingConnection, fail_on_state_key

ACCOUNT = "DUR304183"
TODAY = datetime.date(2026, 11, 12)  # a Thursday
SATURDAY = datetime.date(2026, 11, 14)


def exploding(*args, **kwargs):
    raise AssertionError("this call must not happen")


def raises(error_type):
    def fail(*args, **kwargs):
        raise error_type("injected failure")

    return fail


@contextlib.contextmanager
def frozen_utc(instant: str):
    """Freeze the clock `runner.calendar` reads, at a UTC instant.

    Patches only `runner.calendar`'s reference to the datetime module, so
    the stdlib stays untouched for everything else in the process.
    """
    fixed = datetime.datetime.fromisoformat(instant.replace("Z", "+00:00"))

    class FrozenDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    shim = types.SimpleNamespace(
        datetime=FrozenDatetime, date=datetime.date, timedelta=datetime.timedelta
    )
    with mock.patch.object(calendar, "datetime", shim):
        yield


@dataclass(frozen=True)
class PlacedOrder:
    symbol: str
    side: str
    quantity: int
    limit_price: Decimal
    order_ref: str


class World:
    """Everything outside the process, as plain data a test can arrange.

    `calls` records every outward call by name so a test can prove a call
    did *not* happen. Setting any `*_error` makes that call raise.
    """

    def __init__(self):
        self.authenticated = True
        self.accounts = [ACCOUNT]
        self.positions: dict[str, int] = {}
        self.screen: list[str] = []
        self.assessments: dict[str, str] = {}
        self.prices: dict[str, Decimal | None] = {}
        self.invalidations: dict[str, Decimal] = {}
        self.quotes: dict[str, Decimal] = {}
        self.live_quotes: dict[str, Decimal] = {}
        self.default_assessment = "wait_for_pullback"
        self.default_price: Decimal | None = Decimal("100")
        self.order_result = OrderResult(True, "order-1", 0, "Submitted")
        self.order_hook = None
        self.auth_error = None
        self.accounts_error = None
        self.positions_error = None
        self.screen_error = None
        self.entry_error = None
        self.order_error = None
        self.calls: list[str] = []
        self.orders_placed: list[PlacedOrder] = []
        self.executions: list = []

    def _call(self, name, error):
        self.calls.append(name)
        if error is not None:
            raise error

    def is_authenticated(self) -> bool:
        self._call("auth", self.auth_error)
        return self.authenticated

    def list_accounts(self) -> list[str]:
        self._call("accounts", self.accounts_error)
        return list(self.accounts)

    def live_positions(self) -> dict[str, int]:
        self._call("live_positions", self.positions_error)
        return dict(self.positions)

    def fetch_screen(self) -> list[str]:
        self._call("screen", self.screen_error)
        return list(self.screen)

    def fetch_entry(self, symbol: str) -> EntrySignal:
        self._call(f"entry:{symbol}", self.entry_error)
        return EntrySignal(
            symbol=symbol,
            assessment=self.assessments.get(symbol, self.default_assessment),
            current_price=self.prices.get(symbol, self.default_price),
            invalidation_level=self.invalidations.get(symbol),
            reason="test signal",
        )

    def fills(self) -> list:
        """Broker executions. Empty by default, so tests written before the
        book took its price from the broker still exercise the limit-price
        fallback they were written against."""
        self._call("fills", None)
        return list(self.executions)

    def quote(self, symbol: str) -> Decimal | None:
        self._call(f"quote:{symbol}", None)
        return self.quotes.get(symbol)

    def live_quote(self, symbol: str) -> Decimal | None:
        # Defaults to empty, so a test that sets only `quotes` still
        # exercises the IBKR branch it was written for. Tests about the
        # Finnhub branch populate `live_quotes`.
        self._call(f"live_quote:{symbol}", None)
        return self.live_quotes.get(symbol)

    def place_order(self, symbol, side, quantity, limit_price, order_ref) -> OrderResult:
        self.orders_placed.append(
            PlacedOrder(symbol, side, quantity, limit_price, order_ref)
        )
        self._call(f"order:{symbol}:{side}", self.order_error)
        if self.order_hook is not None:
            self.order_hook()
        return self.order_result

    @property
    def sides_placed(self) -> list[tuple[str, str]]:
        return [(o.symbol, o.side) for o in self.orders_placed]


class RunTest(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)
        store.init_schema(self.conn)
        self.logs: list[str] = []
        self.world = World()
        self._peer_tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._peer_tmpdir.cleanup)

    # -- fixtures ---------------------------------------------------------

    def write_peer_book(self, positions: dict[str, int]) -> str:
        """A box-mate arm's SQLite book, on disk so `store.peer_positions`
        opens it read-only the way the production path does."""
        fd, path = tempfile.mkstemp(dir=self._peer_tmpdir.name, suffix=".db")
        os.close(fd)
        conn = store.connect(path)
        store.init_schema(conn)
        conn.executemany(
            "INSERT INTO positions (symbol, quantity, entry_price, "
            "invalidation_level, opened_at) VALUES (?, ?, NULL, NULL, NULL)",
            list(positions.items()),
        )
        conn.commit()
        conn.close()
        return path

    def corrupt_peer_book(self) -> str:
        """A peer book that exists but cannot be read -- locked, corrupt or
        mid-write. Distinct from an absent one, which contributes nothing."""
        path = pathlib.Path(self._peer_tmpdir.name) / "corrupt.db"
        path.write_bytes(b"this is not a database")
        return str(path)

    def cfg(self, **overrides) -> config.Config:
        defaults = dict(
            account_id=ACCOUNT,
            allocation_usd=Decimal("10000"),
            per_position_usd=Decimal("2000"),
            drawdown_limit=Decimal("0.10"),
            gateway_base="https://localhost:5000/v1/api",
            signals_base="https://finance-api.rxlab.workers.dev",
            db_path=":memory:",
            dry_run=True,
            # Zero here on purpose. These tests pin orchestration
            # arithmetic -- fill clamping, broker precedence, solvency, the
            # cap breach -- and should not move when a pricing knob
            # changes. Spread crossing has its own tests in test_decide.py.
            limit_slippage=Decimal("0"),
            entry_support_band=Decimal("0.03"),
            min_share_price=Decimal("0"),
            take_profit=Decimal("0"),
            max_hold_days=0,
            healthcheck_url=None,
            finnhub_key=None,
        )
        defaults.update(overrides)
        return config.Config(**defaults)

    def deps(self, **overrides) -> run.Deps:
        w = self.world
        defaults = dict(
            conn=self.conn,
            authenticated=w.is_authenticated,
            accounts=w.list_accounts,
            live_positions=w.live_positions,
            fills=w.fills,
            screen=w.fetch_screen,
            entry=w.fetch_entry,
            quote=w.quote,
            live_quote=w.live_quote,
            place_order=w.place_order,
            log=self.logs.append,
            now=lambda: datetime.datetime(2026, 11, 12, 10, 0, 0),
            # No-op sleeper, so the execution poll in _confirm_fills does
            # not spend 8 real seconds per test waiting for a broker that
            # is not there. The wait itself is covered by
            # TestAwaitExecutions, which injects and asserts on its own.
            sleep=lambda _seconds: None,
        )
        defaults.update(overrides)
        return run.Deps(**defaults)

    def hold(self, symbol, quantity, entry_price, *, uninvested, invalidation=None):
        """Seed a believed position, the matching broker position, and cash."""
        self.hold_many(
            [(symbol, quantity, entry_price, invalidation)], uninvested=uninvested
        )

    def hold_many(self, holdings, *, uninvested):
        """Seed several believed positions, their broker counterparts, and cash.

        `holdings` rows are (symbol, quantity, entry_price, invalidation).
        """
        store.save_book(
            self.conn,
            [
                (
                    symbol,
                    quantity,
                    str(entry_price),
                    None if invalidation is None else str(invalidation),
                    "2026-11-10T10:00:00",
                )
                for symbol, quantity, entry_price, invalidation in holdings
            ],
            str(uninvested),
        )
        for symbol, quantity, _entry_price, _invalidation in holdings:
            self.world.positions[symbol] = quantity

    def set_equity(self, equity: Decimal, high_water_mark: Decimal):
        store.set_state(self.conn, store.UNINVESTED_KEY, str(equity))
        store.set_state(self.conn, "high_water_mark", str(high_water_mark))

    def candidate(self, symbol, assessment, price):
        self.world.screen.append(symbol)
        self.world.assessments[symbol] = assessment
        self.world.prices[symbol] = price

    # -- assertions -------------------------------------------------------

    def held_symbols_in_db(self) -> tuple[str, ...]:
        return tuple(row[0] for row in store.load_positions(self.conn))

    def position_quantity_in_db(self, symbol) -> int | None:
        for row in store.load_positions(self.conn):
            if row[0] == symbol:
                return row[1]
        return None

    def uninvested_in_db(self) -> Decimal:
        return Decimal(store.get_state(self.conn, store.UNINVESTED_KEY))

    def logged_symbols(self) -> set[str]:
        rows = self.conn.execute("SELECT symbol FROM decisions").fetchall()
        return {row[0] for row in rows}

    def logged_detail(self, symbol) -> str:
        """The decision-stage detail for `symbol`.

        A symbol that was acted on also has a later `*:submitted` or
        `*:simulated` row; this returns the row from the decision itself.
        """
        rows = self.conn.execute(
            "SELECT detail FROM decisions WHERE symbol = ? AND action NOT LIKE '%:%'",
            (symbol,),
        ).fetchall()
        self.assertEqual(len(rows), 1, f"expected one decision row for {symbol}")
        return rows[0][0]

    def assertLogged(self, fragment):
        self.assertTrue(
            any(fragment in line for line in self.logs),
            f"no log line contained {fragment!r}; logs were {self.logs}",
        )


class TestShortCircuits(RunTest):
    def test_halted_state_stops_before_any_network_call(self):
        killswitch.trip(self.conn, "drawdown 11% on 2026-11-11")

        out = run.execute(
            self.deps(authenticated=exploding, screen=exploding, entry=exploding),
            self.cfg(),
            TODAY,
        )

        self.assertEqual(out.status, "halted")
        self.assertEqual(self.world.calls, [])

    def test_unreadable_state_fails_closed_as_halted(self):
        self.conn.close()

        out = run.execute(self.deps(authenticated=exploding), self.cfg(), TODAY)

        self.assertEqual(out.status, "halted")
        self.assertEqual(self.world.calls, [])

    def test_non_trading_day_skips_without_calling_the_broker(self):
        out = run.execute(self.deps(), self.cfg(), SATURDAY)

        self.assertEqual(out.status, "skipped")
        self.assertEqual(self.world.calls, [])

    def test_unauthenticated_session_degrades_without_ordering(self):
        self.world.authenticated = False

        out = run.execute(self.deps(place_order=exploding), self.cfg(), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.world.orders_placed, [])

    def test_auth_check_that_raises_degrades_rather_than_trading(self):
        self.world.auth_error = OSError("gateway refused the connection")

        out = run.execute(self.deps(place_order=exploding), self.cfg(), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.world.orders_placed, [])

    def test_signal_endpoint_failure_degrades_without_trading(self):
        out = run.execute(
            self.deps(screen=raises(OSError), place_order=exploding), self.cfg(), TODAY
        )

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.world.orders_placed, [])

    def test_entry_endpoint_failure_degrades_without_trading(self):
        self.world.screen = ["AAPL"]
        self.world.entry_error = OSError("worker timed out")

        out = run.execute(self.deps(place_order=exploding), self.cfg(), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.world.orders_placed, [])


class TestUnreachableHeldSignal(RunTest):
    """One unresponsive held name must not cost the whole session.

    This used to `_stop` the run outright, which aborted 3 of 12 live
    sessions (CDNS 18 Nov, IBM 25 Nov, MSFT 30 Nov 2026) and left every
    *other* position unexamined -- including one whose stop was due. The
    three price-and-date exits need nothing from the signals service, so
    the session now degrades to exits-only instead.
    """

    def _entry_failing(self, broken: str):
        def entry(symbol: str):
            if symbol == broken:
                raise OSError("HTTP 429 from finance-query.com")
            return self.world.fetch_entry(symbol)

        return entry

    def test_a_held_name_with_no_signal_no_longer_aborts_the_session(self):
        self.hold("MSFT", 10, Decimal("100"), uninvested=Decimal("5000"))
        out = run.execute(
            self.deps(entry=self._entry_failing("MSFT")), self.cfg(), TODAY
        )

        # Degraded, because a day the strategy could not fully act on must
        # not report success -- but it ran.
        self.assertEqual(out.status, "degraded")
        self.assertLogged("exits only")

    def test_another_position_still_exits_on_its_stop(self):
        # ADBE breached its invalidation level. Before this change MSFT's
        # 429 meant nobody looked at ADBE at all.
        self.hold_many(
            [("MSFT", 10, Decimal("100"), None),
             ("ADBE", 8, Decimal("100"), Decimal("95"))],
            uninvested=Decimal("1000"),
        )
        self.world.live_quotes["ADBE"] = Decimal("90")  # through the stop
        self.world.live_quotes["MSFT"] = Decimal("100")

        out = run.execute(self.deps(entry=self._entry_failing("MSFT")), self.cfg(), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertNotIn("ADBE", self.held_symbols_in_db())
        self.assertIn("invalidation level breached", self.logged_detail("ADBE"))

    def test_the_unreachable_name_itself_still_exits_on_its_stop(self):
        # Its *own* exits need only the stored position and a live price,
        # so being unreachable must not trap it either.
        self.hold("MSFT", 10, Decimal("100"), uninvested=Decimal("1000"),
                  invalidation=Decimal("95"))
        self.world.live_quotes["MSFT"] = Decimal("90")

        out = run.execute(self.deps(entry=self._entry_failing("MSFT")), self.cfg(), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertNotIn("MSFT", self.held_symbols_in_db())

    def test_nothing_is_opened_on_an_exits_only_session(self):
        # The entry table is exactly what an unreachable signal costs, so
        # a candidate that would otherwise be bought must be left alone.
        self.hold("MSFT", 10, Decimal("100"), uninvested=Decimal("8000"))
        self.candidate("AAPL", "buy_now", Decimal("50"))
        self.world.live_quotes["AAPL"] = Decimal("50")
        self.world.live_quotes["MSFT"] = Decimal("100")

        out = run.execute(self.deps(entry=self._entry_failing("MSFT")), self.cfg(), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertEqual([o for o in self.world.sides_placed if o[1] == "BUY"], [])
        self.assertNotIn("AAPL", self.held_symbols_in_db())

    def test_a_blind_held_name_is_priced_before_the_later_candidates(self):
        # Quote order is a budget: this book issues ~435 calls a session
        # against a 60/minute free tier. A held position's price is what
        # the kill switch marks the book with, so it must not queue
        # behind every candidate. Resolving it in a pass after the loop
        # did exactly that -- measured on MMC 2026-11-30, which was
        # rate-limited by the time its turn came and left the session
        # unable to mark the book at all.
        self.hold("MSFT", 10, Decimal("100"), uninvested=Decimal("5000"))
        self.world.screen = ["AAA", "MSFT", "ZZZ"]
        for symbol in ("AAA", "MSFT", "ZZZ"):
            self.world.live_quotes[symbol] = Decimal("100")

        run.execute(self.deps(entry=self._entry_failing("MSFT")), self.cfg(), TODAY)

        order = [c for c in self.world.calls if c.startswith("live_quote:")]
        self.assertLess(order.index("live_quote:MSFT"), order.index("live_quote:ZZZ"))

    def test_a_held_name_with_neither_signal_nor_price_still_stops_the_run(self):
        # Without a price the book cannot be marked to market, so the kill
        # switch has no input. That is the one case that must still abort.
        self.hold("MSFT", 10, Decimal("100"), uninvested=Decimal("1000"))
        self.world.default_price = None

        out = run.execute(
            self.deps(entry=self._entry_failing("MSFT"), place_order=exploding),
            self.cfg(),
            TODAY,
        )

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.world.orders_placed, [])


class TestLivePreflight(RunTest):
    def test_wrong_account_halts_in_live_mode(self):
        self.world.accounts = ["DUR349510"]

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=False), TODAY
        )

        self.assertEqual(out.status, "halted")
        self.assertEqual(self.world.orders_placed, [])
        self.assertNotIn("screen", self.world.calls)

    def test_extra_account_halts_in_live_mode(self):
        self.world.accounts = [ACCOUNT, "DUR349510"]

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=False), TODAY
        )

        self.assertEqual(out.status, "halted")

    def test_live_position_mismatch_halts(self):
        self.hold("AAPL", 10, Decimal("100"), uninvested=Decimal("9000"))
        self.world.positions = {"MSFT": 3}

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=False), TODAY
        )

        self.assertEqual(out.status, "halted")
        self.assertEqual(self.world.orders_placed, [])

    def test_dry_run_never_reconciles_against_the_broker(self):
        # In dry-run the broker holds nothing by definition, so comparing
        # against it would halt on day two.
        self.hold("AAPL", 10, Decimal("100"), uninvested=Decimal("9000"))
        self.world.screen.append("AAPL")  # a working screen, so the day is not degraded
        self.world.positions = {}

        out = run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertNotIn("accounts", self.world.calls)
        self.assertNotIn("live_positions", self.world.calls)

    def test_matching_live_positions_proceed(self):
        self.hold("AAPL", 10, Decimal("100"), uninvested=Decimal("9000"))
        self.world.screen.append("AAPL")

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(out.status, "ok")

    def test_a_symbol_split_across_two_arms_reconciles_against_their_sum(self):
        """Own book holds 5 AAPL, peer holds 7, broker reports 12. Not a mismatch."""
        self.hold("AAPL", 5, Decimal("100"), uninvested=Decimal("9000"))
        peer = self.write_peer_book({"AAPL": 7})
        self.world.positions["AAPL"] = 12
        self.world.screen.append("AAPL")

        out = run.execute(
            self.deps(), self.cfg(dry_run=False, peer_db_paths=(peer,), book="signal"), TODAY
        )

        self.assertEqual(out.status, "ok")

    def test_a_broker_quantity_short_of_the_sum_halts(self):
        self.hold("AAPL", 5, Decimal("100"), uninvested=Decimal("9000"))
        peer = self.write_peer_book({"AAPL": 7})
        self.world.positions["AAPL"] = 9

        out = run.execute(
            self.deps(place_order=exploding),
            self.cfg(dry_run=False, peer_db_paths=(peer,), book="signal"),
            TODAY,
        )

        self.assertEqual(out.status, "halted")
        self.assertEqual(self.world.orders_placed, [])

    def test_the_halt_message_separates_this_arm_from_its_peers(self):
        self.hold("AAPL", 5, Decimal("100"), uninvested=Decimal("9000"))
        peer = self.write_peer_book({"AAPL": 7})
        self.world.positions["AAPL"] = 9

        out = run.execute(
            self.deps(place_order=exploding),
            self.cfg(dry_run=False, peer_db_paths=(peer,), book="signal"),
            TODAY,
        )

        # Three distinct figures, each pinned by value rather than by a
        # word that would still be present if the figures were wrong or
        # missing: the broker's 9, this arm's 5, its peers' 7.
        self.assertIn("{'AAPL': 9}", out.detail)
        self.assertIn("{'AAPL': 5}", out.detail)
        self.assertIn("{'AAPL': 7}", out.detail)

    def test_an_unreadable_peer_book_halts_rather_than_raising(self):
        """Fail closed, but as a halt -- a traceback here kills the run
        before the kill switch has marked the book."""
        self.hold("AAPL", 5, Decimal("100"), uninvested=Decimal("9000"))
        good = self.write_peer_book({"AAPL": 7})
        corrupt = self.corrupt_peer_book()

        out = run.execute(
            self.deps(place_order=exploding),
            self.cfg(dry_run=False, peer_db_paths=(good, corrupt), book="signal"),
            TODAY,
        )

        self.assertEqual(out.status, "halted")
        self.assertEqual(self.world.orders_placed, [])
        # Names the one peer that actually failed, not every configured
        # peer -- with several peers, naming all of them leaves a human
        # unable to tell which book is corrupt.
        self.assertIn(corrupt, out.detail)
        self.assertNotIn(good, out.detail)

    def test_reconciliation_still_does_not_trip_the_sticky_halt(self):
        self.hold("AAPL", 5, Decimal("100"), uninvested=Decimal("9000"))
        peer = self.write_peer_book({"AAPL": 7})
        self.world.positions["AAPL"] = 9

        run.execute(
            self.deps(place_order=exploding),
            self.cfg(dry_run=False, peer_db_paths=(peer,), book="signal"),
            TODAY,
        )

        self.assertFalse(killswitch.is_halted(self.conn))

    def test_peers_configured_without_an_arm_name_halt_before_any_order(self):
        """The supervisor reports this but cannot stop it: it cannot halt,
        cannot write, its cron line discards its exit code, and its first
        pass is 10:40 -- after both arms have run. By then two arms with an
        empty `book` have emitted byte-identical refs and `_confirm_fills`
        has recorded one arm's price, quantity and commission into the
        other's book."""
        peer = self.write_peer_book({})

        out = run.execute(
            self.deps(place_order=exploding),
            self.cfg(dry_run=False, peer_db_paths=(peer,), book=""),
            TODAY,
        )

        self.assertEqual(out.status, "halted")
        self.assertEqual(self.world.orders_placed, [])
        self.assertIn("ROBOFOLIO_BOOK", out.detail)

    def test_a_named_arm_with_peers_proceeds(self):
        peer = self.write_peer_book({})
        self.world.screen.append("AAPL")

        out = run.execute(
            self.deps(), self.cfg(dry_run=False, peer_db_paths=(peer,), book="signal"), TODAY
        )

        self.assertEqual(out.status, "ok")

    def test_a_config_halt_does_not_trip_the_sticky_flag(self):
        """A human fixes the config; they should not also have to clear a
        flag only a human can clear."""
        peer = self.write_peer_book({})

        run.execute(
            self.deps(place_order=exploding),
            self.cfg(dry_run=False, peer_db_paths=(peer,), book=""),
            TODAY,
        )

        self.assertFalse(killswitch.is_halted(self.conn))

    def test_an_unnamed_arm_with_no_peers_is_unaffected(self):
        """Every box ran with an empty ROBOFOLIO_BOOK until this branch."""
        self.world.screen.append("AAPL")

        out = run.execute(self.deps(), self.cfg(dry_run=False, book=""), TODAY)

        self.assertEqual(out.status, "ok")

    def test_a_mismatch_with_no_peers_configured_still_names_broker_and_arm(self):
        """With no peers, `peers` is always `{}`, so the three-part detail
        collapses to two live figures -- but it must still be those two,
        not the pre-peer wording this replaced."""
        self.hold("AAPL", 5, Decimal("100"), uninvested=Decimal("9000"))
        self.world.positions["AAPL"] = 9

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=False), TODAY
        )

        self.assertEqual(out.status, "halted")
        self.assertIn("{'AAPL': 9}", out.detail)
        self.assertIn("{'AAPL': 5}", out.detail)


class TestDryRun(RunTest):
    def test_dry_run_simulates_a_fill_and_persists_the_position(self):
        self.candidate("AAPL", "buy_now", Decimal("355.00"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "ok")
        self.assertEqual(out.actions_taken, 1)
        self.assertEqual(self.held_symbols_in_db(), ("AAPL",))
        self.assertEqual(self.position_quantity_in_db("AAPL"), 5)  # 2000 // 355
        self.assertEqual(self.uninvested_in_db(), Decimal("8225.00"))

    def test_dry_run_never_calls_the_order_endpoint(self):
        self.candidate("AAPL", "buy_now", Decimal("355.00"))

        out = run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertEqual(self.world.orders_placed, [])
        self.assertEqual([c for c in self.world.calls if c.startswith("order")], [])

    def test_dry_run_book_carries_forward_to_the_next_run(self):
        self.candidate("AAPL", "buy_now", Decimal("355.00"))
        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        # Day two: same candidate, already held, so no second open.
        out = run.execute(self.deps(), self.cfg(dry_run=True), datetime.date(2026, 11, 13))

        self.assertEqual(out.status, "ok")
        self.assertEqual(out.actions_taken, 0)
        self.assertEqual(self.position_quantity_in_db("AAPL"), 5)

    def test_avoid_closes_a_held_position(self):
        self.hold("AAPL", 10, Decimal("90"), uninvested=Decimal("9100"))
        self.candidate("AAPL", "avoid", Decimal("100"))

        out = run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertEqual(self.held_symbols_in_db(), ())
        self.assertEqual(self.uninvested_in_db(), Decimal("10100"))

    def test_an_open_the_allocation_cannot_cover_is_skipped(self):
        # Nothing but cash bounds spending: after losses the
        # book holds less than the allocation while every open is still
        # sized at the full per-position amount. Spending cash it does not
        # hold would mean trading on the account's other capital.
        store.set_state(self.conn, store.UNINVESTED_KEY, "999")
        self.candidate("AAPL", "buy_now", Decimal("100"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "ok")
        self.assertEqual(self.held_symbols_in_db(), ())
        self.assertEqual(self.uninvested_in_db(), Decimal("999"))
        self.assertLogged("insufficient uninvested allocation")

    def test_left_over_cash_buys_a_smaller_sixth_position(self):
        # The live book on 2026-12-29: five held, 1,071.73 idle, eight
        # names at buy_now. One smaller open, then the rest is too little.
        self.hold_many([(s, 4, Decimal("100"), None) for s in
                        ("AAPL", "AVGO", "COST", "META", "MSFT")],
                       uninvested=Decimal("1071.73"))
        for symbol in ("NVDA", "JPM"):
            self.candidate(symbol, "buy_now", Decimal("100"))

        out = run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertEqual(len(self.held_symbols_in_db()), 6)
        self.assertEqual(self.position_quantity_in_db("NVDA"), 10)
        self.assertEqual(self.uninvested_in_db(), Decimal("71.73"))

    def test_a_run_never_commits_more_cash_than_the_book_holds(self):
        store.set_state(self.conn, store.UNINVESTED_KEY, "8000")
        for symbol in ("AAPL", "AVGO", "COST", "META", "MSFT"):
            self.candidate(symbol, "buy_now", Decimal("100"))

        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(len(self.held_symbols_in_db()), 4)  # 4 x 2000, not 5
        self.assertEqual(self.uninvested_in_db(), Decimal("0"))

    def test_unrecognised_assessment_never_trades(self):
        # It is also the only assessment on offer, so the day could not
        # have acted at all and reports `degraded` rather than `ok`.
        self.candidate("AAPL", "sell_everything_now", Decimal("100"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "degraded")
        self.assertEqual(out.actions_taken, 0)
        self.assertEqual(self.held_symbols_in_db(), ())

    def test_one_unrecognised_assessment_among_valid_ones_stays_ok(self):
        self.candidate("AAPL", "sell_everything_now", Decimal("100"))
        self.candidate("MSFT", "wait_for_pullback", Decimal("100"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "ok")
        self.assertEqual(out.actions_taken, 0)


class TestPricing(RunTest):
    def test_ibkr_quote_is_preferred_over_the_entry_price(self):
        self.candidate("AAPL", "buy_now", Decimal("1000"))
        self.world.quotes["AAPL"] = Decimal("500")

        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(self.position_quantity_in_db("AAPL"), 4)  # 2000 // 500
        self.assertLogged("ibkr_quote")

    def test_entry_price_is_used_and_logged_when_no_quote_exists(self):
        self.candidate("AAPL", "buy_now", Decimal("500"))

        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(self.position_quantity_in_db("AAPL"), 4)
        self.assertLogged("entry_current_price")

    def test_a_failing_quote_falls_back_to_the_entry_price(self):
        self.candidate("AAPL", "buy_now", Decimal("500"))

        run.execute(
            self.deps(quote=raises(OSError)), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(self.position_quantity_in_db("AAPL"), 4)

    def test_a_candidate_with_no_price_at_all_is_not_traded(self):
        self.candidate("AAPL", "buy_now", None)

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "ok")
        self.assertEqual(self.held_symbols_in_db(), ())


class TestKillSwitch(RunTest):
    def test_drawdown_breach_trips_the_halt_and_persists_it(self):
        self.set_equity(Decimal("8900"), high_water_mark=Decimal("10000"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(), TODAY
        )

        self.assertEqual(out.status, "halted")
        self.assertTrue(killswitch.is_halted(self.conn))

    def test_halt_attempts_to_flatten_open_positions(self):
        self.hold("AAPL", 10, Decimal("190"), uninvested=Decimal("7900"))
        self.set_equity(Decimal("7900"), high_water_mark=Decimal("10000"))

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertIn(("AAPL", "SELL"), self.world.sides_placed)

    def test_the_halt_is_persisted_before_flattening_is_attempted(self):
        # Load-bearing ordering: a crash or broker error part-way through
        # flattening must still leave the strategy halted.
        self.hold("AAPL", 10, Decimal("190"), uninvested=Decimal("7900"))
        self.set_equity(Decimal("7900"), high_water_mark=Decimal("10000"))
        halted_when_ordering = []
        self.world.order_hook = lambda: halted_when_ordering.append(
            killswitch.is_halted(self.conn)
        )

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(halted_when_ordering, [True])

    def test_halt_persists_even_when_flattening_fails(self):
        self.hold("AAPL", 10, Decimal("190"), uninvested=Decimal("7900"))
        self.set_equity(Decimal("7900"), high_water_mark=Decimal("10000"))
        self.world.order_error = OSError("gateway went away mid-flatten")

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(out.status, "halted")
        self.assertTrue(killswitch.is_halted(self.conn))
        self.assertEqual(self.held_symbols_in_db(), ("AAPL",))

    def test_a_missing_price_for_a_held_position_degrades_without_trading(self):
        # equity() cannot be computed, so the kill switch has no input and
        # the run must refuse to trade rather than guess.
        self.hold("AAPL", 10, Decimal("190"), uninvested=Decimal("7900"))
        self.world.prices["AAPL"] = None
        self.candidate("MSFT", "buy_now", Decimal("100"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.held_symbols_in_db(), ("AAPL",))
        self.assertLogged("equity could not be determined")

    def test_a_zero_high_water_mark_degrades_instead_of_raising(self):
        self.set_equity(Decimal("0"), high_water_mark=Decimal("0"))
        self.candidate("AAPL", "buy_now", Decimal("100"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.held_symbols_in_db(), ())
        self.assertLogged("equity could not be determined")

    def test_the_high_water_mark_ratchets_up_but_never_down(self):
        self.set_equity(Decimal("10500"), high_water_mark=Decimal("10000"))
        run.execute(self.deps(), self.cfg(), TODAY)
        self.assertEqual(store.get_state(self.conn, "high_water_mark"), "10500")

        self.set_equity(Decimal("10100"), high_water_mark=Decimal("10500"))
        run.execute(self.deps(), self.cfg(), TODAY)
        self.assertEqual(store.get_state(self.conn, "high_water_mark"), "10500")

    def test_the_kill_switch_is_rechecked_before_every_order(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.candidate("MSFT", "buy_now", Decimal("100"))
        self.world.order_hook = lambda: killswitch.trip(self.conn, "tripped by an operator")

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(self.world.sides_placed, [("AAPL", "BUY")])
        self.assertEqual(out.status, "halted")


class TestLiveFills(RunTest):
    def test_partial_fill_updates_the_book_to_the_filled_quantity(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.order_result = OrderResult(True, "1", 2, "")

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(self.position_quantity_in_db("AAPL"), 2)
        self.assertEqual(self.uninvested_in_db(), Decimal("9800"))

    def test_broker_positions_take_precedence_over_the_submitted_quantity(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.order_hook = lambda: self.world.positions.update({"AAPL": 7})

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(self.position_quantity_in_db("AAPL"), 7)
        self.assertEqual(self.uninvested_in_db(), Decimal("9300"))

    def test_empty_broker_positions_do_not_wipe_the_book(self):
        # The /portfolio positions field names are unverified: a wrong name
        # yields {} rather than an error, which must never read as "flat".
        self.candidate("AAPL", "buy_now", Decimal("100"))

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(self.position_quantity_in_db("AAPL"), 20)
        self.assertLogged("reported no positions")

    def test_a_broker_quantity_above_the_order_is_clamped(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.order_hook = lambda: self.world.positions.update({"AAPL": 999})

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(self.position_quantity_in_db("AAPL"), 20)

    def test_an_unfilled_close_does_not_fund_a_same_day_open(self):
        # A close decided today must not credit its proceeds to the cash
        # available for today's opens: these are DAY limit orders priced
        # off the last daily close and frequently do not fill. Funding a
        # buy from a sell that never fills spends the account's
        # unallocated capital.
        self.hold("AAPL", 10, Decimal("200"), uninvested=Decimal("0"))
        self.candidate("AAPL", "avoid", Decimal("200"))
        self.candidate("MSFT", "buy_now", Decimal("100"))
        # Nothing of the SELL fills; the BUY would have filled in full.
        self.world.order_hook = lambda: self.world.positions.update({"MSFT": 20})

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertNotIn(("MSFT", "BUY"), self.world.sides_placed)
        self.assertIsNone(self.position_quantity_in_db("MSFT"))
        self.assertEqual(self.uninvested_in_db(), Decimal("0"))
        self.assertLogged("insufficient uninvested allocation")

    def test_a_partially_filled_close_leaves_the_book_solvent(self):
        self.hold("AAPL", 10, Decimal("200"), uninvested=Decimal("2000"))
        self.candidate("AAPL", "avoid", Decimal("200"))
        self.candidate("MSFT", "buy_now", Decimal("100"))
        # The buy fills in full; only 5 of the 10 AAPL actually sell.
        self.world.order_hook = lambda: self.world.positions.update({"AAPL": 5, "MSFT": 20})

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertEqual(self.position_quantity_in_db("MSFT"), 20)
        self.assertEqual(self.position_quantity_in_db("AAPL"), 5)
        self.assertEqual(self.uninvested_in_db(), Decimal("1000"))  # 2000 - 2000 + 1000

    def test_a_fill_beyond_the_order_halts_instead_of_persisting_negative_cash(self):
        # Last line of defence: a quantity reported by the broker is not
        # bounded by anything the run decided, so the solvency invariant is
        # checked on the finished book.
        store.set_state(self.conn, store.UNINVESTED_KEY, "2000")
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.order_result = OrderResult(True, "1", 50, "")  # 50, not the 20 ordered

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(out.status, "halted")
        self.assertTrue(killswitch.is_halted(self.conn))
        self.assertEqual(self.held_symbols_in_db(), ())  # negative book not persisted
        self.assertEqual(self.uninvested_in_db(), Decimal("2000"))
        self.assertLogged("negative uninvested cash")

    def test_a_book_already_carrying_negative_cash_halts(self):
        store.set_state(self.conn, store.UNINVESTED_KEY, "-500")

        out = run.execute(self.deps(place_order=exploding), self.cfg(), TODAY)

        self.assertEqual(out.status, "halted")
        self.assertTrue(killswitch.is_halted(self.conn))

    def test_an_unsubmitted_order_leaves_the_book_alone_and_degrades(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.order_result = OrderResult(False, None, 0, "prompt not resolved")

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.held_symbols_in_db(), ())

    def test_an_order_error_degrades_without_corrupting_the_book(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.order_error = OSError("connection reset")

        out = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.held_symbols_in_db(), ())


class TestSignalHealth(RunTest):
    """Finding 5. Both clients tolerate a response that changed shape, which
    is right at the parsing layer -- but a run that could not have acted at
    all must not send a success ping. Weeks of green checks while the
    strategy is structurally incapable of acting is the one silent failure
    the dead-man's switch cannot see, because the runner is running."""

    def test_an_empty_screen_degrades_rather_than_reporting_success(self):
        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "degraded")
        self.assertIn("zero candidates", out.detail)
        self.assertLogged("SIGNALS UNUSABLE")

    def test_no_recognised_assessment_anywhere_degrades(self):
        for symbol in ("NVDA", "AAPL", "MSFT"):
            self.candidate(symbol, "", Decimal("100"))  # fetch_entry's fallback

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "degraded")
        self.assertIn("recognised entry assessment", out.detail)

    def test_a_quiet_day_of_valid_assessments_is_still_ok(self):
        # The legitimate quiet day: every symbol answered, nothing acted
        # on. A run that trades nothing and logs why is a successful run.
        for symbol in ("NVDA", "AAPL", "MSFT"):
            self.candidate(symbol, "wait_for_pullback", Decimal("100"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "ok")
        self.assertEqual(out.actions_taken, 0)

    def test_an_empty_screen_still_marks_held_positions_and_checks_drawdown(self):
        # The degradation must not short-circuit the kill switch: the
        # screener going quiet is not a reason to stop measuring drawdown.
        self.hold("AAPL", 50, Decimal("200"), uninvested=Decimal("0"))
        self.world.prices["AAPL"] = Decimal("100")  # 10000 -> 5000
        store.set_state(self.conn, "high_water_mark", "10000")

        out = run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "halted")
        self.assertTrue(killswitch.is_halted(self.conn))


class TestCandidateRanking(RunTest):
    RANKED = ["NVDA", "GOOGL", "XOM", "META", "MSFT", "MRK", "UNH", "JPM", "AAPL", "AVGO"]

    def rank_all_buyable(self):
        for symbol in self.RANKED:
            self.candidate(symbol, "buy_now", Decimal("100"))

    def test_the_cash_takes_the_top_ranked_names_not_the_alphabetical_ones(self):
        # Finding 4. 10 candidates, 2000 each against a 10000
        # allocation: the cash guard binds, so the order
        # of the assessed set is the selection rule. Alphabetical order
        # would have taken AAPL, AVGO, GOOGL, JPM and META.
        self.rank_all_buyable()

        out = run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertEqual(
            set(self.held_symbols_in_db()), {"NVDA", "GOOGL", "XOM", "META", "MSFT"}
        )

    def test_each_decision_records_the_rank_it_was_considered_at(self):
        self.rank_all_buyable()

        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertIn("screen rank 1/10", self.logged_detail("NVDA"))
        self.assertIn("screen rank 10/10", self.logged_detail("AVGO"))

    def test_a_holding_that_left_the_screen_is_logged_as_unranked(self):
        self.hold("KO", 10, Decimal("50"), uninvested=Decimal("9500"))
        self.candidate("NVDA", "buy_now", Decimal("100"))

        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertIn("held, not in today's screen", self.logged_detail("KO"))


class TestBookPersistence(RunTest):
    def test_a_failed_cash_write_leaves_yesterdays_whole_book_intact(self):
        # Finding 1. Two commits would leave MSFT durable beside the old
        # 8000 cash figure: equity overstated by 2000, in the opposite
        # direction from the solvency invariant so the negative-cash guard
        # cannot see it, and invisible to reconciliation because the
        # positions themselves are right.
        self.hold("AAPL", 10, Decimal("200"), uninvested=Decimal("8000"))
        self.world.prices["AAPL"] = Decimal("200")
        self.candidate("MSFT", "buy_now", Decimal("200"))
        failing = FailingConnection(
            self.conn, fail_on_state_key(store.UNINVESTED_KEY)
        )

        out = run.execute(self.deps(conn=failing), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.held_symbols_in_db(), ("AAPL",))
        self.assertEqual(self.position_quantity_in_db("AAPL"), 10)
        self.assertEqual(self.uninvested_in_db(), Decimal("8000"))

    def test_positions_without_a_cash_row_refuse_to_trade(self):
        # Finding 3. Review Focus #4 applied to the cash key: absent state
        # is not a fresh start. Defaulting to the allocation here would
        # hand the strategy 10000 of buying power on top of 5000 of stock
        # and ratchet the high-water mark to 15000.
        store.save_book(
            self.conn, [("AAPL", 25, "200", None, "2026-11-10T10:00:00")], "5000"
        )
        self.conn.execute(
            "DELETE FROM state WHERE key = ?", (store.UNINVESTED_KEY,)
        )
        self.conn.commit()
        self.world.positions["AAPL"] = 25
        self.candidate("MSFT", "buy_now", Decimal("100"))

        out = run.execute(
            self.deps(place_order=exploding), self.cfg(dry_run=True), TODAY
        )

        self.assertEqual(out.status, "degraded")
        self.assertEqual(self.held_symbols_in_db(), ("AAPL",))
        self.assertIsNone(store.get_state(self.conn, store.UNINVESTED_KEY))
        self.assertIsNone(store.get_state(self.conn, "high_water_mark"))
        self.assertLogged("state row is missing")

    def test_an_empty_book_with_no_cash_row_still_starts_at_the_allocation(self):
        # The genuinely fresh start: no positions, no cash row. This must
        # keep working -- day one has to come from somewhere.
        self.candidate("AAPL", "buy_now", Decimal("100"))

        out = run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertEqual(out.status, "ok")
        self.assertEqual(self.uninvested_in_db(), Decimal("8000"))  # 10000 - 20*100


class TestLogging(RunTest):
    def test_every_assessed_symbol_is_logged_to_the_decisions_table(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.candidate("MSFT", "avoid", Decimal("100"))
        self.hold("NVDA", 4, Decimal("50"), uninvested=Decimal("9800"))

        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)

        self.assertTrue({"AAPL", "MSFT", "NVDA"} <= self.logged_symbols())

    def test_a_skipped_day_is_still_recorded(self):
        run.execute(self.deps(), self.cfg(), SATURDAY)

        rows = self.conn.execute("SELECT run_date, action FROM decisions").fetchall()
        self.assertEqual(rows, [("2026-11-14", "skipped")])


class TestOrderRef(RunTest):
    def test_order_ref_is_stable_for_the_same_day_symbol_and_side(self):
        self.assertEqual(
            run.order_ref(datetime.date(2026, 11, 12), "AAPL", "BUY", ""),
            run.order_ref(datetime.date(2026, 11, 12), "AAPL", "BUY", ""),
        )

    def test_order_ref_distinguishes_date_symbol_and_side(self):
        refs = {
            run.order_ref(datetime.date(2026, 11, 12), "AAPL", "BUY", ""),
            run.order_ref(datetime.date(2026, 11, 13), "AAPL", "BUY", ""),
            run.order_ref(datetime.date(2026, 11, 12), "MSFT", "BUY", ""),
            run.order_ref(datetime.date(2026, 11, 12), "AAPL", "SELL", ""),
        }
        self.assertEqual(len(refs), 4)

    def test_order_ref_carries_the_arm_when_one_is_named(self):
        ref = run.order_ref(datetime.date(2026, 12, 19), "AAPL", "BUY", "value")
        self.assertEqual(ref, "2026-12-19-value-AAPL-BUY")

    def test_order_ref_is_unchanged_when_no_arm_is_named(self):
        ref = run.order_ref(datetime.date(2026, 12, 19), "AAPL", "BUY", "")
        self.assertEqual(ref, "2026-12-19-AAPL-BUY")

    def test_two_arms_buying_one_symbol_do_not_collide(self):
        day, sym = datetime.date(2026, 12, 19), "AAPL"
        self.assertNotEqual(
            run.order_ref(day, sym, "BUY", "quant"),
            run.order_ref(day, sym, "BUY", "value"),
        )

    def test_every_order_ref_call_in_run_py_passes_a_book(self):
        """Structural, like test_supervise's. A missed call site makes the
        placement ref and the lookup ref disagree inside one run, which
        presents as a limit_fallback rather than as an error."""
        source = pathlib.Path(run.__file__).read_text()
        calls = re.findall(r"order_ref\(([^)]*)\)", source)
        for call in calls:
            if call.startswith("run_date"):   # the definition itself
                continue
            self.assertIn("book", call, f"order_ref call without a book: {call}")

    def test_order_ref_is_sent_with_the_order(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(
            self.world.orders_placed[0].order_ref, "2026-11-12-AAPL-BUY"
        )


class TestRunDate(unittest.TestCase):
    def test_run_date_comes_from_eastern_time_not_utc(self):
        # 2026-11-15 00:30 UTC is still Saturday 19:30 in New York.
        with frozen_utc("2026-11-15T00:30:00Z"):
            self.assertEqual(run.resolve_run_date(), datetime.date(2026, 11, 14))


class TestMain(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "robofolio.sqlite3")

    @contextlib.contextmanager
    def env(self, **extra):
        """Run `main` against a controlled environment, with its own output
        captured so the test run's output stays pristine."""
        values = {"ROBOFOLIO_DB_PATH": self.db_path, "ROBOFOLIO_ACCOUNT_ID": ACCOUNT}
        values.update(extra)
        with (
            mock.patch.dict(os.environ, values, clear=True),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            yield

    def test_ok_exits_zero(self):
        with self.env(), mock.patch.object(
            run, "execute", return_value=run.RunOutcome("ok", 0, "nothing to do")
        ):
            self.assertEqual(run.main([]), 0)

    def test_skipped_exits_zero(self):
        with self.env(), mock.patch.object(
            run, "execute", return_value=run.RunOutcome("skipped", 0, "not a trading day")
        ):
            self.assertEqual(run.main(["--once"]), 0)

    def test_halted_exits_one(self):
        with self.env(), mock.patch.object(
            run, "execute", return_value=run.RunOutcome("halted", 0, "halt flag is set")
        ):
            self.assertEqual(run.main([]), 1)

    def test_degraded_exits_one(self):
        with self.env(), mock.patch.object(
            run, "execute", return_value=run.RunOutcome("degraded", 0, "signals down")
        ):
            self.assertEqual(run.main([]), 1)

    def test_an_unhandled_error_exits_one_without_trading(self):
        with self.env(), mock.patch.object(run, "execute", side_effect=OSError("boom")):
            self.assertEqual(run.main([]), 1)

    def test_a_malformed_numeric_setting_returns_one_instead_of_raising(self):
        # load_config itself raises on this, so it has to sit inside the
        # guard: cron must get an exit code, not a traceback.
        with self.env(ROBOFOLIO_ALLOCATION_USD="10,000"), mock.patch.object(
            run, "execute", side_effect=exploding
        ):
            self.assertEqual(run.main([]), 1)

    def test_a_missing_db_path_refuses_to_run(self):
        with self.env(ROBOFOLIO_DB_PATH=""), mock.patch.object(
            run, "execute", side_effect=exploding
        ):
            self.assertEqual(run.main([]), 1)

    def test_an_unknown_argument_is_rejected(self):
        with self.env():
            self.assertEqual(run.main(["--live"]), 2)


if __name__ == "__main__":
    unittest.main()


class TestPriceSourcePrecedence(RunTest):
    """Finnhub first, then IBKR, then the signals feed's last close.

    Measured mid-session on 2026-11-13: the signal box's IBKR snapshot had
    no price fields at all, the quant box's was delayed ~15 minutes, and
    Finnhub was 0.1-0.6 minutes old. Every run until then priced limits off
    yesterday's close, which the design predicted would not fill.
    """

    def _run_with(self, *, live=None, ibkr=None, close=Decimal("100")):
        self.world.screen = ["AAPL"]
        self.world.default_price = close
        if live is not None:
            self.world.live_quotes["AAPL"] = live
        if ibkr is not None:
            self.world.quotes["AAPL"] = ibkr
        run.execute(self.deps(), self.cfg(), datetime.date(2026, 11, 12))
        return [line for line in self.logs if "AAPL:" in line]

    def test_finnhub_wins_when_every_source_has_a_price(self):
        lines = self._run_with(live=Decimal("111"), ibkr=Decimal("222"))
        self.assertIn("from finnhub", lines[0])
        self.assertIn("111", lines[0])

    def test_ibkr_is_used_when_finnhub_has_nothing(self):
        lines = self._run_with(live=None, ibkr=Decimal("222"))
        self.assertIn("from ibkr_quote", lines[0])

    def test_the_last_close_is_the_final_fallback(self):
        lines = self._run_with(live=None, ibkr=None, close=Decimal("333"))
        self.assertIn("from entry_current_price", lines[0])

    def test_a_finnhub_failure_falls_through_rather_than_failing_the_run(self):
        def boom(_symbol):
            raise OSError("finnhub unreachable")

        self.world.screen = ["AAPL"]
        self.world.quotes["AAPL"] = Decimal("222")
        outcome = run.execute(
            self.deps(live_quote=boom), self.cfg(), datetime.date(2026, 11, 12)
        )
        self.assertEqual(outcome.status, "ok")
        self.assertTrue(any("from ibkr_quote" in line for line in self.logs))


class TestUnreachableEntrySignals(RunTest):
    """A flaky symbol must not cost the whole day.

    This used to stop the run for any symbol. With ~20 names that was
    nearly free; over ~100 it is not, and the service does return the
    occasional 500 (measured on WBA, 2026-11-16). Aborting costs every
    opportunity plus the mark-to-market the kill switch runs on, so a
    screened symbol is skipped.

    A *held* symbol used to be fatal on the reasoning that a position
    whose assessment is unknown cannot be exited correctly. It can:
    `decide.position_exits` reads only the stored position and a live
    price. The day now degrades to exits-only -- see
    `TestUnreachableHeldSignal`.
    """

    def test_a_screened_symbol_that_fails_is_skipped_not_fatal(self):
        def entry(symbol):
            if symbol == "MSFT":
                raise OSError("HTTP Error 500")
            return self.world.fetch_entry(symbol)

        self.world.screen = ["AAPL", "MSFT"]
        outcome = run.execute(self.deps(entry=entry), self.cfg(dry_run=True), TODAY)
        self.assertEqual(outcome.status, "ok")
        self.assertTrue(any("MSFT: skipped" in line for line in self.logs))

    def test_a_held_symbol_that_fails_degrades_rather_than_stopping(self):
        self.hold("AAPL", 5, Decimal("300"), uninvested=Decimal("8500"))
        # Finnhub is the only price source left for a blind held name:
        # `/entry.current_price` came from the service that just failed,
        # and IBKR returns no price fields during trading on this
        # account. Realistic, because the three real aborts were
        # finance-query.com failures with Finnhub healthy.
        self.world.live_quotes["AAPL"] = Decimal("300")

        def entry(symbol):
            if symbol == "AAPL":
                raise OSError("HTTP Error 500")
            return self.world.fetch_entry(symbol)

        outcome = run.execute(self.deps(entry=entry), self.cfg(dry_run=True), TODAY)
        self.assertEqual(outcome.status, "degraded")
        self.assertIn("held AAPL", outcome.detail)
        # The distinction that matters: it reached the end of the session
        # rather than returning at the fetch loop, so the book was marked
        # to market and every other position was examined.
        self.assertLogged("equity")
        self.assertIn("AAPL", self.held_symbols_in_db())  # no exit was due


class TestExecutionMetrics(RunTest):
    """Every order's quote, limit and fill is kept, and every session leaves a row.

    These numbers were all in hand already and then discarded: the quote,
    the limit and the fill existed only as text in `runner.log`, the
    commission was applied to cash and forgotten, and a closed position's
    row is deleted outright, which is where realised P&L went. The
    consequence was that no performance figure could be read from the
    database -- every one had to be reconstructed from cash plus marks.
    """

    def _execution(self, ref, symbol, qty, price, side="BUY", commission="1.00"):
        return broker.Trade(
            symbol=symbol, side=side, quantity=Decimal(qty), price=Decimal(price),
            time="20261116-15:05:37", exchange="BATS",
            commission=Decimal(commission), order_ref=ref,
        )

    def _fills(self):
        return self.conn.execute(
            "SELECT symbol, side, quoted_price, limit_price, fill_price,"
            " fill_source, quantity, commission, entry_price, realized_pnl"
            " FROM fills ORDER BY id"
        ).fetchall()

    def _runs(self):
        return self.conn.execute(
            "SELECT run_date, status, actions_taken, equity, positions FROM runs"
        ).fetchall()

    def test_a_simulated_buy_records_the_quote_the_limit_and_its_source(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.live_quotes["AAPL"] = Decimal("100")
        run.execute(self.deps(), self.cfg(limit_slippage=Decimal("0.002")), TODAY)

        [row] = self._fills()
        symbol, side, quoted, limit, fill, source, qty, _comm, _entry, _pnl = row
        self.assertEqual((symbol, side, source), ("AAPL", "BUY", "simulated"))
        self.assertEqual(Decimal(quoted), Decimal("100"))
        self.assertEqual(Decimal(limit), Decimal("100.200"))  # quote * 1.002
        # A dry run has no broker, so the limit is the only price there is.
        self.assertEqual(Decimal(fill), Decimal("100.200"))
        # 2000 per position // a 100.20 limit, not // the 100 quote.
        self.assertEqual(qty, 19)

    def test_a_broker_fill_is_recorded_as_such_with_the_real_price(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.live_quotes["AAPL"] = Decimal("100")
        ref = run.order_ref(TODAY, "AAPL", "BUY", "")
        self.world.executions = [self._execution(ref, "AAPL", "20", "99.00")]

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        [row] = self._fills()
        _sym, _side, quoted, limit, fill, source, _qty, comm, _entry, _pnl = row
        self.assertEqual(source, "broker")
        self.assertEqual(Decimal(quoted), Decimal("100"))
        self.assertEqual(Decimal(fill), Decimal("99.00"))
        self.assertEqual(Decimal(comm), Decimal("1.00"))
        # The whole point: the fill beat the limit, which is the thing the
        # offset question turns on.
        self.assertLess(Decimal(fill), Decimal(limit))

    def test_a_missing_execution_is_flagged_not_passed_off_as_a_fill(self):
        # No execution reported, so the book falls back to the limit. That
        # row must not look like a real fill -- it is a worst case, and
        # counting it as a price paid is what cost $31.75 on day one.
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.live_quotes["AAPL"] = Decimal("100")
        self.world.executions = []

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        [row] = self._fills()
        self.assertEqual(row[5], "limit_fallback")

    def test_a_close_records_its_entry_price_and_realised_pnl(self):
        # The position row is deleted on close, so these two columns are
        # the only surviving record of what the trade made.
        self.hold("AAPL", 10, Decimal("100"), uninvested=Decimal("9000"),
                  invalidation=Decimal("95"))
        self.world.live_quotes["AAPL"] = Decimal("90")  # through the stop
        self.world.positions = {"AAPL": 10}
        ref = run.order_ref(TODAY, "AAPL", "SELL", "")
        self.world.executions = [
            self._execution(ref, "AAPL", "10", "90.00", side="SELL")
        ]

        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        [row] = self._fills()
        self.assertEqual(row[1], "SELL")
        self.assertEqual(Decimal(row[8]), Decimal("100"))          # entry_price
        # (90 - 100) * 10 - 1.00 commission
        self.assertEqual(Decimal(row[9]), Decimal("-101.00"))
        self.assertEqual(store.load_positions(self.conn), ())

    def test_every_session_leaves_exactly_one_run_row(self):
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.live_quotes["AAPL"] = Decimal("100")
        run.execute(self.deps(), self.cfg(), TODAY)

        [(run_date, status, actions, equity, positions)] = self._runs()
        self.assertEqual(run_date, TODAY.isoformat())
        self.assertEqual(status, "ok")
        self.assertEqual(actions, 1)
        self.assertEqual(Decimal(equity), Decimal("10000"))
        # Pre-trade: the mark is taken at step 7, the same instant the kill
        # switch reads it, so the series is comparable day to day at a
        # fixed point in the session rather than mid-way through trading.
        self.assertEqual(positions, 0)

    def test_a_skipped_day_still_leaves_a_row(self):
        # Otherwise a day the strategy deliberately did nothing is
        # indistinguishable from a run that never happened.
        run.execute(self.deps(), self.cfg(), SATURDAY)

        [(run_date, status, actions, equity, _positions)] = self._runs()
        self.assertEqual((run_date, status, actions), (SATURDAY.isoformat(), "skipped", 0))
        self.assertIsNone(equity)  # never computed, so not invented


class TestBookRecordsActualFills(RunTest):
    """The broker is the authority on price and commission, not just quantity.

    Measured on the first live day: all four orders filled better than
    their limits, by 0.19% to 1.03%, and each carried $1.00 commission the
    book ignored. That was $31.75 of drift on day one in the one number
    the drawdown kill switch reads.
    """

    def _execution(self, ref, symbol, qty, price, commission="1.00"):
        return broker.Trade(
            symbol=symbol, side="BUY", quantity=Decimal(qty), price=Decimal(price),
            time="20261116-15:05:37", exchange="BATS",
            commission=Decimal(commission), order_ref=ref,
        )

    def test_the_book_records_the_fill_price_not_the_limit(self):
        self.world.screen = ["AAPL"]
        self.world.assessments = {"AAPL": "buy_now"}
        self.world.prices = {"AAPL": Decimal("100")}
        self.world.live_positions_result = {"AAPL": 20}
        ref = run.order_ref(TODAY, "AAPL", "BUY", "")
        # Filled a dollar better than the quote the limit was derived from.
        self.world.executions = [self._execution(ref, "AAPL", "20", "99.00")]
        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)
        [(symbol, quantity, entry_price, *_rest)] = store.load_positions(self.conn)
        self.assertEqual(symbol, "AAPL")
        self.assertEqual(Decimal(entry_price), Decimal("99.00"))

    def test_commission_is_deducted_from_cash(self):
        self.world.screen = ["AAPL"]
        self.world.assessments = {"AAPL": "buy_now"}
        self.world.prices = {"AAPL": Decimal("100")}
        self.world.live_positions_result = {"AAPL": 20}
        ref = run.order_ref(TODAY, "AAPL", "BUY", "")
        self.world.executions = [self._execution(ref, "AAPL", "20", "100.00", "1.00")]
        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)
        cash = Decimal(store.get_state(self.conn, store.UNINVESTED_KEY))
        # 10000 - (20 * 100) - 1 commission
        self.assertEqual(cash, Decimal("7999"))

    def test_a_missing_execution_falls_back_to_the_limit_and_says_so(self):
        self.world.screen = ["AAPL"]
        self.world.assessments = {"AAPL": "buy_now"}
        self.world.prices = {"AAPL": Decimal("100")}
        self.world.live_positions_result = {"AAPL": 20}
        self.world.executions = []
        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)
        self.assertTrue(any("no execution found" in line for line in self.logs))


class TestAwaitExecutions(RunTest):
    """The trades endpoint lags submission, so the read has to wait.

    Measured in production 2026-11-17: MSFT was submitted and the
    executions read back in the same second, found nothing, and the book
    fell back to the limit price -- which is exactly the drift that
    reading executions was added to remove.
    """

    def _execution(self, ref, symbol="AAPL", qty="20", price="99.00"):
        return broker.Trade(
            symbol=symbol, side="BUY", quantity=Decimal(qty), price=Decimal(price),
            time="20261117-15:05:41", exchange="BATS",
            commission=Decimal("1.00"), order_ref=ref,
        )

    def test_an_execution_reported_immediately_costs_no_wait(self):
        slept = []
        ref = run.order_ref(TODAY, "AAPL", "BUY", "")
        deps = self.deps(fills=lambda: [self._execution(ref)], sleep=slept.append)
        out = run._await_executions(deps, [ref])
        self.assertIn(ref, out)
        self.assertEqual(slept, [])

    def test_it_waits_and_retries_when_the_endpoint_lags(self):
        ref = run.order_ref(TODAY, "AAPL", "BUY", "")
        calls = {"n": 0}

        def fills():
            calls["n"] += 1
            return [self._execution(ref)] if calls["n"] >= 3 else []

        slept = []
        out = run._await_executions(self.deps(fills=fills, sleep=slept.append), [ref])
        self.assertIn(ref, out)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(slept), 2)

    def test_it_gives_up_after_the_budget_and_says_so(self):
        ref = run.order_ref(TODAY, "AAPL", "BUY", "")
        slept = []
        out = run._await_executions(self.deps(fills=lambda: [], sleep=slept.append), [ref])
        self.assertEqual(out, {})
        self.assertEqual(len(slept), run._EXECUTION_POLL_ATTEMPTS - 1)
        self.assertTrue(any("no execution reported" in line for line in self.logs))

    def test_it_waits_for_every_ref_not_just_the_first(self):
        # A partial report must not end the wait, or the second order
        # silently records at its limit.
        a = run.order_ref(TODAY, "AAPL", "BUY", "")
        b = run.order_ref(TODAY, "MSFT", "BUY", "")
        calls = {"n": 0}

        def fills():
            calls["n"] += 1
            out = [self._execution(a)]
            if calls["n"] >= 2:
                out.append(self._execution(b, symbol="MSFT"))
            return out

        out = run._await_executions(self.deps(fills=fills, sleep=lambda _: None), [a, b])
        self.assertEqual(sorted(out), sorted([a, b]))

    def test_nothing_submitted_means_no_call_and_no_wait(self):
        slept = []
        called = {"n": 0}

        def fills():
            called["n"] += 1
            return []

        out = run._await_executions(self.deps(fills=fills, sleep=slept.append), [])
        self.assertEqual((out, called["n"], slept), ({}, 0, []))

    def test_a_raising_fills_call_is_tolerated_rather_than_fatal(self):
        def boom():
            raise OSError("connection reset")

        out = run._await_executions(
            self.deps(fills=boom, sleep=lambda _: None), [run.order_ref(TODAY, "AAPL", "BUY", "")]
        )
        self.assertEqual(out, {})

    def test_the_wait_duration_is_logged_so_it_can_be_measured(self):
        # The right wait is not known; it is being measured in production,
        # and the log is the only place that measurement can come from.
        ref = run.order_ref(TODAY, "AAPL", "BUY", "")
        calls = {"n": 0}

        def fills():
            calls["n"] += 1
            return [self._execution(ref)] if calls["n"] >= 2 else []

        run._await_executions(self.deps(fills=fills, sleep=lambda _: None), [ref])
        self.assertTrue(any("executions reported after" in line for line in self.logs))


class TestSettleLateFills(RunTest):
    """2026-12-24: two closes filled 43 and 49 seconds after the run stopped
    polling. The book kept the shares and never saw the cash, so every later
    session halted on reconciliation with nothing able to clear it."""

    def record(self, symbol, side, quantity, price, source, *, commission="0", entry=None):
        ref = f"2026-11-11-{symbol}-{side}"
        store.log_fill(
            self.conn, "2026-11-11", symbol, side, ref, None, price, price,
            source, quantity, commission, entry, None,
        )
        return ref

    def execution(self, ref, symbol, side, quantity, price, commission="1.00"):
        self.world.executions.append(broker.Trade(
            symbol=symbol, side=side, quantity=Decimal(quantity), price=Decimal(price),
            time="20261111-15:23:27", exchange="BATS",
            commission=Decimal(commission), order_ref=ref,
        ))

    def settle(self):
        cfg = self.cfg(dry_run=False)
        return run._settle_late_fills(self.deps(), cfg, run.load_book(self.conn, cfg))

    def fill_row(self, ref):
        return self.conn.execute(
            "SELECT quantity, fill_price, fill_source, commission, realized_pnl"
            " FROM fills WHERE ref = ?", (ref,)
        ).fetchone()

    def test_a_close_that_filled_after_the_run_is_booked_and_the_run_proceeds(self):
        self.hold("MRNA", 21, "231.92", uninvested="5000")
        ref = self.record("MRNA", "SELL", 0, "245.64772", "limit_fallback", entry="231.92")
        self.execution(ref, "MRNA", "SELL", "21", "245.65", "1.11")
        self.world.positions = {}
        self.candidate("AAPL", "wait_for_pullback", Decimal("100"))

        outcome = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)

        self.assertEqual(outcome.status, "ok", outcome.detail)
        self.assertEqual(self.held_symbols_in_db(), ())
        self.assertEqual(self.uninvested_in_db(), Decimal("10157.54"))
        self.assertEqual(self.fill_row(ref), (21, "245.65", "broker", "1.11", "287.22"))

    def late_sale(self):
        self.hold("MRNA", 21, "231.92", uninvested="5000")
        ref = self.record("MRNA", "SELL", 0, "245.64772", "limit_fallback", entry="231.92")
        self.execution(ref, "MRNA", "SELL", "21", "245.65", "1.11")
        self.world.positions = {}
        self.candidate("AAPL", "wait_for_pullback", Decimal("100"))

    def test_an_empty_first_reply_is_asked_again(self):
        """2026-12-30: the first reply lacked the sales and the run halted."""
        self.late_sale()
        replies = [[], []]

        def fills():
            return replies.pop() if replies else list(self.world.executions)

        outcome = run.execute(self.deps(fills=fills), self.cfg(dry_run=False), TODAY)
        self.assertEqual(outcome.status, "ok", outcome.detail)
        self.assertEqual(self.uninvested_in_db(), Decimal("10157.54"))

    def test_a_reply_missing_only_the_late_sale_is_asked_again(self):
        self.late_sale()
        other = replace(self.world.executions[0], symbol="NET", order_ref="2026-11-11-NET-SELL")
        replies = [[other]]

        def fills():
            return replies.pop() if replies else list(self.world.executions)

        outcome = run.execute(self.deps(fills=fills), self.cfg(dry_run=False), TODAY)
        self.assertEqual(outcome.status, "ok", outcome.detail)

    def test_a_mismatch_nothing_explains_still_halts_after_the_budget(self):
        self.hold("MRNA", 21, "231.92", uninvested="5000")
        self.world.positions = {}
        slept = []
        outcome = run.execute(
            self.deps(fills=lambda: [], sleep=slept.append), self.cfg(dry_run=False), TODAY
        )
        self.assertEqual(outcome.status, "halted")
        self.assertEqual(len(slept), run._SETTLE_ATTEMPTS - 1)
        self.assertGreaterEqual(min(slept), 5)

    def test_agreement_on_the_first_reply_costs_no_wait(self):
        self.hold("ALK", 141, "35.23", uninvested="5000")
        ref = self.record("ALK", "BUY", 141, "35.23", "broker", commission="1.00")
        self.execution(ref, "ALK", "BUY", "141", "35.23")
        self.world.positions = {"ALK": 141}
        slept = []
        cfg = self.cfg(dry_run=False)
        run._settle_late_fills(self.deps(sleep=slept.append), cfg, run.load_book(self.conn, cfg))
        self.assertEqual(slept, [])

    def test_settling_twice_moves_cash_once(self):
        self.hold("MRNA", 21, "231.92", uninvested="5000")
        ref = self.record("MRNA", "SELL", 0, "245.64772", "limit_fallback", entry="231.92")
        self.execution(ref, "MRNA", "SELL", "21", "245.65", "1.11")
        first = self.settle()
        self.assertEqual(self.settle(), first)
        self.assertEqual(self.uninvested_in_db(), Decimal("10157.54"))

    def test_an_open_whose_remainder_filled_late_is_topped_up(self):
        # CE, 2026-12-14: 100 of 117 were reported when the run looked.
        self.hold("CE", 100, "42.51", uninvested="5000")
        ref = self.record("CE", "BUY", 100, "42.51", "broker", commission="1.00")
        self.execution(ref, "CE", "BUY", "100", "42.51")
        self.execution(ref, "CE", "BUY", "17", "42.51", "0")
        bk = self.settle()
        self.assertEqual(bk.positions[0].quantity, 117)
        self.assertEqual(bk.uninvested, Decimal("4277.33"))

    def test_an_open_booked_at_its_limit_is_repriced(self):
        self.hold("SHAK", 73, "67.57488", uninvested="5000")
        ref = self.record("SHAK", "BUY", 73, "67.57488", "limit_fallback")
        self.execution(ref, "SHAK", "BUY", "73", "67.50")
        bk = self.settle()
        self.assertEqual(bk.positions[0].entry_price, Decimal("67.50"))
        self.assertEqual(bk.uninvested, Decimal("5004.46624"))

    def test_a_fill_already_booked_correctly_is_left_alone(self):
        self.hold("ALK", 141, "35.23", uninvested="5000")
        ref = self.record("ALK", "BUY", 141, "35.23", "broker", commission="1.00")
        self.execution(ref, "ALK", "BUY", "141", "35.23")
        self.assertEqual(self.settle().uninvested, Decimal("5000"))

    def test_a_box_mates_execution_is_ignored(self):
        self.hold("ACN", 10, "100", uninvested="5000")
        self.execution("2026-11-11-value-ACN-SELL", "ACN", "SELL", "10", "110")
        self.assertEqual(self.settle().positions[0].quantity, 10)

    def test_a_sale_of_more_than_the_book_holds_is_refused_and_still_halts(self):
        self.hold("ACN", 5, "100", uninvested="5000")
        ref = self.record("ACN", "SELL", 0, "110", "limit_fallback")
        self.execution(ref, "ACN", "SELL", "10", "110")
        self.world.positions = {}
        outcome = run.execute(self.deps(), self.cfg(dry_run=False), TODAY)
        self.assertEqual(outcome.status, "halted")
        self.assertEqual(self.uninvested_in_db(), Decimal("5000"))
        self.assertLogged("cannot settle")

    def test_an_unavailable_trade_list_changes_nothing(self):
        self.hold("MRNA", 21, "231.92", uninvested="5000")
        self.record("MRNA", "SELL", 0, "245.64772", "limit_fallback")

        def boom():
            raise OSError("connection reset")

        cfg = self.cfg(dry_run=False)
        bk = run._settle_late_fills(self.deps(fills=boom), cfg, run.load_book(self.conn, cfg))
        self.assertEqual(bk.positions[0].quantity, 21)

    def test_a_dry_run_never_settles(self):
        self.hold("MRNA", 21, "231.92", uninvested="5000")
        ref = self.record("MRNA", "SELL", 0, "245.64772", "limit_fallback")
        self.execution(ref, "MRNA", "SELL", "21", "245.65")
        run.execute(self.deps(), self.cfg(dry_run=True), TODAY)
        self.assertEqual(self.held_symbols_in_db(), ("MRNA",))

    def test_the_book_and_the_fill_rows_are_written_together(self):
        """Cash without the corrected row would be credited again next run."""
        self.hold("MRNA", 21, "231.92", uninvested="5000")
        bad = store.FillCorrection("r", 21, None, None, "broker", None)
        with self.assertRaises(Exception):
            store.save_settlement(self.conn, [bad], [("X", 1)], "9999")
        self.assertEqual(self.uninvested_in_db(), Decimal("5000"))
        self.assertEqual(self.held_symbols_in_db(), ("MRNA",))


class TestExecutionPollRespectsTheBroker(unittest.TestCase):
    def test_the_poll_is_no_faster_than_the_documented_pacing(self):
        # IBKR allows /iserver/account/trades once per five seconds and
        # locks the address out for minutes on a breach.
        self.assertGreaterEqual(run._EXECUTION_POLL_WAIT_SECONDS, 5)

    def test_the_budget_covers_the_late_fills_that_were_measured(self):
        budget = (run._EXECUTION_POLL_ATTEMPTS - 1) * run._EXECUTION_POLL_WAIT_SECONDS
        self.assertGreaterEqual(budget, 60)


class TestNeverConcludeZeroFillOnAnOpen(RunTest):
    """A stale positions snapshot must not read as "the order missed".

    Production, 2026-11-19: four positions were opened while MSFT was
    already held. MSFT kept the positions response non-empty, so it was
    believed; the four new symbols had not appeared in it yet and were
    each recorded as a zero fill. The book kept 8,335 of cash it had
    already spent, the broker held four positions the book had never
    heard of, and the next run would have halted on reconciliation.
    """

    def _execution(self, ref, symbol, qty, price="100.00"):
        return broker.Trade(
            symbol=symbol, side="BUY", quantity=Decimal(qty), price=Decimal(price),
            time="20261119-15:09:50", exchange="BATS",
            commission=Decimal("1.00"), order_ref=ref,
        )

    def test_an_execution_outranks_a_stale_positions_snapshot(self):
        action = decide.Action("AAPL", "open", 20, Decimal("100"), "test")
        fill = broker.Fill(Decimal("20"), Decimal("99.00"), Decimal("1.00"))
        out = run._confirmed_quantity(self.deps(), action, {"MSFT": 3}, 0, 20, fill)
        self.assertEqual(out, 20)

    def test_an_open_missing_from_a_non_empty_snapshot_records_the_submitted_quantity(self):
        # The exact production shape: MSFT present, the new symbol absent.
        action = decide.Action("AAPL", "open", 20, Decimal("100"), "test")
        out = run._confirmed_quantity(self.deps(), action, {"MSFT": 3}, 0, 20, None)
        self.assertEqual(out, 20)
        self.assertTrue(any("does not show the 20 ordered yet" in line for line in self.logs))

    def test_a_close_missing_from_the_snapshot_is_still_treated_as_unfilled(self):
        # The opposite lean, and deliberately so: assuming a sale went
        # through would credit proceeds that may not exist, overstating
        # the cash the settled-cash guard reads.
        action = decide.Action("AAPL", "close", 10, Decimal("100"), "test")
        out = run._confirmed_quantity(self.deps(), action, {"AAPL": 10}, 10, 0, None)
        self.assertEqual(out, 0)

    def test_a_confirmed_close_is_recorded_from_its_execution(self):
        action = decide.Action("AAPL", "close", 10, Decimal("100"), "test")
        fill = broker.Fill(Decimal("10"), Decimal("101.00"), Decimal("1.00"))
        out = run._confirmed_quantity(self.deps(), action, {"AAPL": 10}, 10, 0, fill)
        self.assertEqual(out, 10)

    def test_an_execution_larger_than_the_order_is_clamped(self):
        action = decide.Action("AAPL", "open", 20, Decimal("100"), "test")
        fill = broker.Fill(Decimal("50"), Decimal("99.00"), Decimal("1.00"))
        self.assertEqual(run._confirmed_quantity(self.deps(), action, {}, 0, 20, fill), 20)

    def test_a_partial_execution_is_recorded_and_reported(self):
        action = decide.Action("AAPL", "open", 20, Decimal("100"), "test")
        fill = broker.Fill(Decimal("7"), Decimal("99.00"), Decimal("1.00"))
        self.assertEqual(run._confirmed_quantity(self.deps(), action, {}, 0, 20, fill), 7)
        self.assertTrue(any("executed 7 of 20" in line for line in self.logs))

    def test_an_empty_snapshot_still_falls_back_as_it_always_did(self):
        action = decide.Action("AAPL", "open", 20, Decimal("100"), "test")
        self.assertEqual(run._confirmed_quantity(self.deps(), action, {}, 0, 20, None), 20)

    def test_the_whole_run_records_an_open_the_snapshot_has_not_caught_up_with(self):
        # End to end, as it happened: the order fills, neither the
        # executions nor the positions snapshot shows it in time, and the
        # book must still hold the stock rather than the cash.
        self.world.screen = ["AAPL"]
        self.world.assessments = {"AAPL": "buy_now"}
        self.world.prices = {"AAPL": Decimal("100")}
        self.world.live_positions_result = {"MSFT": 3}   # stale: no AAPL yet
        self.world.executions = []
        run.execute(self.deps(), self.cfg(dry_run=False), TODAY)
        self.assertIn("AAPL", self.held_symbols_in_db())
        self.assertLess(self.uninvested_in_db(), Decimal("10000"))


class TestTwoArmsShareOneAccount(RunTest):
    """A box-mate's shares must not be differenced against this arm's book.

    `deps.live_positions` reports one quantity per symbol for the whole
    account. A close of this arm's 10 while a peer holds 50 of the same
    name differences to -40, clamps to "no fill", and the book keeps a
    position it has already sold. The next run then computes 10 + 50
    against a broker 60-10=50 and *both* arms halt on reconciliation --
    the exact outcome one book per arm exists to prevent.

    The lag that exposes it is measured, not hypothetical: on 2026-11-17
    the executions endpoint reported nothing inside the ~8s budget, which
    is why `_await_executions` exists at all. With no execution the
    positions snapshot is the only authority left, and that snapshot is
    account-wide.
    """

    def test_a_close_is_differenced_against_the_account_not_this_arm_alone(self):
        # 60 held before across both arms, 50 after: this arm's 10 sold.
        action = decide.Action("AAPL", "close", 10, Decimal("100"), "test")
        out = run._confirmed_quantity(self.deps(), action, {"AAPL": 50}, 60, 0, None)
        self.assertEqual(out, 10)

    def test_a_lagged_close_beside_a_larger_peer_holding_leaves_the_book(self):
        peer = self.write_peer_book({"AAPL": 50})
        self.hold("AAPL", 10, Decimal("100"), uninvested=Decimal("8000"),
                  invalidation=Decimal("95"))
        self.world.positions["AAPL"] = 60       # the account: both arms
        self.world.live_quotes["AAPL"] = Decimal("90")   # through the stop
        self.world.screen.append("AAPL")
        # The executions endpoint lags past the poll budget, so the
        # account-wide snapshot is the only authority left.
        self.world.executions = []
        self.world.order_hook = lambda: self.world.positions.update({"AAPL": 50})

        run.execute(self.deps(), self.cfg(dry_run=False, peer_db_paths=(peer,), book="signal"), TODAY)

        self.assertNotIn("AAPL", self.held_symbols_in_db())

    def test_an_open_beside_a_peer_holding_records_only_this_arms_shares(self):
        peer = self.write_peer_book({"AAPL": 50})
        self.world.positions["AAPL"] = 50
        self.candidate("AAPL", "buy_now", Decimal("100"))
        self.world.live_quotes["AAPL"] = Decimal("100")
        self.world.order_hook = lambda: self.world.positions.update({"AAPL": 70})

        run.execute(self.deps(), self.cfg(dry_run=False, peer_db_paths=(peer,), book="signal"), TODAY)

        self.assertEqual(self.position_quantity_in_db("AAPL"), 20)  # 2000 // 100

    def test_an_unreadable_peer_is_named_rather_than_raised(self):
        good = self.write_peer_book({"AAPL": 7})
        corrupt = self.corrupt_peer_book()

        peers, failure = run._peer_positions((good, corrupt))

        self.assertEqual(peers, {"AAPL": 7})
        self.assertIn(corrupt, failure)

    def test_a_peer_unreadable_after_the_orders_is_logged_not_raised(self):
        """Past the orders there is nothing left to halt, so this degrades.

        It degrades to the pre-peer arithmetic, which leans the safe way
        for a close: the position stays on the book and no proceeds are
        credited, for the next run to reconcile.
        """
        corrupt = self.corrupt_peer_book()
        self.world.positions["AAPL"] = 50
        bk = run.Book(
            uninvested=Decimal("8000"),
            positions=(run.Position("AAPL", 10, Decimal("100"), None, "2026-11-10T10:00:00"),),
        )
        action = decide.Action("AAPL", "close", 10, Decimal("100"), "test")

        out = run._confirm_fills(
            self.deps(), self.cfg(dry_run=False, peer_db_paths=(corrupt,), book="signal"), bk,
            {}, [(action, "SELL")], {"AAPL": 10}, {"AAPL": 10},
            "2026-11-12T10:00:00", TODAY,
        )

        self.assertLogged("could not read peer book")
        self.assertEqual([p.symbol for p in out.positions], ["AAPL"])


class TestNothingIsDefinedAfterTheMainGuard(unittest.TestCase):
    """`if __name__ == "__main__"` must be the last statement in an entry point.

    Run as a script, Python executes top to bottom and the guard *calls
    main()* the moment it is reached -- so anything defined below it does
    not exist yet when main runs. Imported, the whole module executes
    first and the name resolves fine.

    So the unit suite cannot see this: it imports. Measured in production
    on 2026-12-01, when a helper appended below the guard took the live
    signal run down with
    `NameError("name '_record_run_outcome' is not defined")` while 499
    tests passed. That is the third import-versus-execute defect in this
    project, after the `Deps.bars` annotation and `place_limit_order`
    sending its price as a string -- in every case the suite was blind
    because of *how* it loads the code rather than what it asserts.

    This checks the shape of the file instead of its behaviour, which is
    the only thing a hermetic test can do here.
    """

    def test_the_guard_is_the_last_statement_in_every_entry_point(self):
        for module in ("runner/run.py", "runner/runquant.py"):
            with self.subTest(module=module):
                source = pathlib.Path(module).read_text()
                tree = ast.parse(source)
                guards = [
                    index
                    for index, node in enumerate(tree.body)
                    if isinstance(node, ast.If)
                    and ast.dump(node.test).find("__main__") != -1
                ]
                self.assertEqual(len(guards), 1, f"{module}: expected one __main__ guard")
                trailing = tree.body[guards[0] + 1:]
                self.assertEqual(
                    [type(node).__name__ for node in trailing],
                    [],
                    f"{module}: {len(trailing)} statement(s) follow the __main__ guard; "
                    "anything defined there is invisible to main() when run as a script",
                )
