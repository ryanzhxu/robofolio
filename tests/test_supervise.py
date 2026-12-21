"""The supervisor: hourly invariant checks, off market time.

Every check here exists because the thing it looks for actually went
wrong in the week of 2026-11-30. The conid check is the important one --
IBKR's search ordering is unstable, so "it resolved correctly once" is
not evidence it still does.

Nothing in this module may place an order, write a book, or change a
config. It observes and reports.
"""

import datetime
import os
import pathlib
import tempfile
import unittest
from decimal import Decimal

from runner import store, supervise
from runner.config import Config


def cfg(**overrides) -> Config:
    base = dict(
        account_id="DUR349510",
        allocation_usd=Decimal("100000"),
        per_position_usd=Decimal("5000"),
        max_positions=20,
        drawdown_limit=Decimal("0.10"),
        gateway_base="https://localhost:5000/v1/api",
        signals_base="https://api.stock.ryanxu.dev",
        db_path="/tmp/x.db",
        dry_run=False,
        limit_slippage=Decimal("0.002"),
        entry_support_band=Decimal("0.025"),
        min_share_price=Decimal("20"),
        take_profit=Decimal("0.05"),
        max_hold_days=90,
        healthcheck_url="https://hc-ping.com/abc",
        finnhub_key="k",
    )
    base.update(overrides)
    return Config(**base)


class TestConfigInvariants(unittest.TestCase):
    def test_a_sane_config_passes(self):
        self.assertEqual(supervise.check_config(cfg()).status, "ok")

    def test_a_book_that_could_outspend_its_allocation_fails(self):
        # 20 x 10,000 = 200,000 against a 100,000 allocation. Nothing in
        # IBKR enforces the difference; the allocation is a strategy
        # fiction defended only by this arithmetic.
        check = supervise.check_config(cfg(per_position_usd=Decimal("10000")))
        self.assertEqual(check.status, "fail")
        self.assertIn("200000", check.detail)

    def test_a_missing_healthcheck_url_warns(self):
        # Not fatal, but it means a run that never fires is invisible --
        # which is the whole point of the dead-man's switch.
        self.assertEqual(supervise.check_config(cfg(healthcheck_url=None)).status, "warn")

    def test_config_rejects_an_arm_listing_its_own_database_as_a_peer(self):
        # Doing so sums this arm's own positions into themselves, failing
        # reconciliation every run with a message that looks like a
        # broker disagreement rather than the typo it is.
        check = supervise.check_config(
            cfg(db_path="/x/quant.db", peer_db_paths=("/x/quant.db",), book="quant")
        )
        self.assertEqual(check.status, "fail")
        self.assertIn("its own", check.detail)

    def test_config_rejects_peers_configured_without_an_arm_name(self):
        """Two arms with an empty ROBOFOLIO_BOOK emit identical order refs and
        cross-attribute each other's fills."""
        check = supervise.check_config(
            cfg(db_path="/x/a.db", peer_db_paths=("/x/b.db",), book="")
        )
        self.assertEqual(check.status, "fail")
        self.assertIn("ROBOFOLIO_BOOK", check.detail)

    def test_the_own_database_guard_is_not_fooled_by_a_different_spelling(self):
        """`~/robofolio/quant.db`, `/home/ubuntu/robofolio/quant.db` and a
        relative path are the same file. An exact string compare lets the
        typo through, and the run then shows a fake broker disagreement
        rather than naming the mistake."""
        with tempfile.TemporaryDirectory() as tmp:
            own = os.path.join(tmp, "quant.db")
            pathlib.Path(own).touch()
            spelt_differently = os.path.join(tmp, ".", "quant.db")

            check = supervise.check_config(
                cfg(db_path=own, peer_db_paths=(spelt_differently,), book="quant")
            )

            self.assertEqual(check.status, "fail")
            self.assertIn("its own", check.detail)


class TestReconciliation(unittest.TestCase):
    def test_agreement_passes(self):
        check = supervise.check_reconciliation({"AAPL": 10}, {"AAPL": 10}, {})
        self.assertEqual(check.status, "ok")

    def test_a_quantity_mismatch_fails_and_names_the_symbol(self):
        check = supervise.check_reconciliation({"AAPL": 10}, {"AAPL": 9}, {})
        self.assertEqual(check.status, "fail")
        self.assertIn("AAPL", check.detail)

    def test_a_position_the_broker_does_not_have_fails(self):
        check = supervise.check_reconciliation({"AAPL": 10}, {}, {})
        self.assertEqual(check.status, "fail")

    def test_a_position_only_the_broker_has_fails(self):
        # The direction that matters most: something was bought that the
        # book does not know about.
        check = supervise.check_reconciliation({}, {"AAPL": 10}, {})
        self.assertEqual(check.status, "fail")
        self.assertIn("AAPL", check.detail)

    def test_reconciliation_passes_when_the_arms_sum_to_the_broker(self):
        check = supervise.check_reconciliation({"AAPL": 5}, {"AAPL": 12}, {"AAPL": 7})
        self.assertEqual(check.status, "ok")

    def test_reconciliation_fails_when_the_sum_is_short(self):
        check = supervise.check_reconciliation({"AAPL": 5}, {"AAPL": 9}, {"AAPL": 7})
        self.assertEqual(check.status, "fail")

    def test_a_mismatch_names_this_arm_and_its_peers_separately(self):
        """`book=12` for an arm holding 5 beside a peer holding 7 is a
        number matching no database on the box. Task 3 split the halt
        detail into broker / this arm / its peers for exactly this reason,
        and this output lands in the daily digest, which is read more
        often than a halt log."""
        check = supervise.check_reconciliation({"AAPL": 5}, {"AAPL": 9}, {"AAPL": 7})

        self.assertIn("broker=9", check.detail)
        self.assertIn("5", check.detail)
        self.assertIn("7", check.detail)
        self.assertNotIn("12", check.detail)


class TestDrawdown(unittest.TestCase):
    def test_healthy_headroom_passes(self):
        check = supervise.check_drawdown(Decimal("99000"), Decimal("100000"), Decimal("0.10"))
        self.assertEqual(check.status, "ok")

    def test_more_than_half_the_limit_warns(self):
        # The signal book went 2.23% -> 4.53% in one day, so "halfway
        # there" is worth saying out loud before it trips.
        check = supervise.check_drawdown(Decimal("94000"), Decimal("100000"), Decimal("0.10"))
        self.assertEqual(check.status, "warn")

    def test_reaching_the_limit_fails(self):
        check = supervise.check_drawdown(Decimal("90000"), Decimal("100000"), Decimal("0.10"))
        self.assertEqual(check.status, "fail")

    def test_a_zero_high_water_mark_is_not_a_division(self):
        check = supervise.check_drawdown(Decimal("0"), Decimal("0"), Decimal("0.10"))
        self.assertEqual(check.status, "warn")


class TestFillSources(unittest.TestCase):
    def test_all_broker_fills_pass(self):
        self.assertEqual(supervise.check_fill_sources(["broker"] * 20).status, "ok")

    def test_a_high_fallback_rate_warns(self):
        # 3 of 20 on the first live session was tolerable. A third of
        # them means the executions endpoint is not keeping up and the
        # recorded prices are limits, not fills.
        rows = ["limit_fallback"] * 7 + ["broker"] * 13
        check = supervise.check_fill_sources(rows)
        self.assertEqual(check.status, "warn")
        self.assertIn("7", check.detail)

    def test_no_fills_yet_is_not_a_problem(self):
        self.assertEqual(supervise.check_fill_sources([]).status, "ok")

    def test_simulated_rows_are_excluded_from_the_rate(self):
        # Dry-run rows are not evidence about the executions endpoint.
        rows = ["simulated"] * 20
        self.assertEqual(supervise.check_fill_sources(rows).status, "ok")


class TestConidChecks(unittest.TestCase):
    def test_every_symbol_resolving_passes(self):
        check = supervise.check_conids(["AAPL", "MSFT"], lambda s: 1 if s == "AAPL" else 2)
        self.assertEqual(check.status, "ok")

    def test_an_unresolvable_symbol_fails_and_is_named(self):
        # Before the 2026-12-01 fix this returned a futures contract
        # instead of None, so "resolves to something" was never the
        # test -- it has to resolve to a US stock or to nothing.
        check = supervise.check_conids(["AAPL", "MMC"], lambda s: None if s == "MMC" else 1)
        self.assertEqual(check.status, "fail")
        self.assertIn("MMC", check.detail)

    def test_a_resolver_that_raises_is_reported_not_swallowed(self):
        def boom(_symbol):
            raise OSError("gateway refused")

        check = supervise.check_conids(["AAPL"], boom)
        self.assertEqual(check.status, "fail")

    def test_held_symbols_come_first_in_the_rotation(self):
        # A held position's contract matters more than a candidate's:
        # it is what an exit would be placed against.
        order = supervise.conid_targets(
            held=("ZZZZ",), universe=("AAAA", "BBBB", "CCCC", "DDDD"),
            slice_size=2, slice_index=0,
        )
        self.assertEqual(order[0], "ZZZZ")

    def test_the_rotation_covers_the_universe_across_slices(self):
        universe = tuple(f"S{i:02d}" for i in range(10))
        seen = set()
        for index in range(5):
            seen.update(supervise.conid_targets(
                held=(), universe=universe, slice_size=2, slice_index=index,
            ))
        self.assertEqual(seen, set(universe))

    def test_a_held_symbol_is_not_checked_twice(self):
        targets = supervise.conid_targets(
            held=("S00",), universe=("S00", "S01"), slice_size=2, slice_index=0,
        )
        self.assertEqual(len(targets), len(set(targets)))


class TestNightlyMaintenance(unittest.TestCase):
    """An unauthenticated gateway is not a failure, it is a nightly event.

    IBKR runs maintenance ~23:45-00:45 ET: the session goes
    unauthenticated and IBeam's soft re-auth fails throughout it, then
    recovers on its own. A 24/7 checker that calls that a failure would
    fail-ping every night, and an alert that cries wolf stops being read
    -- the same reasoning that replaced eight per-job emails with one
    digest.
    """

    def test_an_unauthenticated_gateway_warns_rather_than_failing(self):
        self.assertEqual(supervise.check_auth(lambda: False).status, "warn")

    def test_an_authenticated_gateway_passes(self):
        self.assertEqual(supervise.check_auth(lambda: True).status, "ok")

    def test_an_auth_call_that_raises_warns(self):
        def boom():
            raise OSError("connection refused")

        self.assertEqual(supervise.check_auth(boom).status, "warn")

    def test_a_symbol_sold_today_does_not_fail_reconciliation(self):
        """IBKR reports a sold symbol at 0 rather than omitting it.

        `book.apply_sell` drops a position the moment it reaches zero, so
        without the same `q != 0` filter `run._preflight` applies, the two
        disagree on every symbol sold that day. Measured 2026-12-21: AMAT
        and TSLA sold at 10:22 and four consecutive passes reported
        `AMAT book=None broker=0` while the run that made the sales
        reconciled fine.
        """
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init_schema(conn)
        store.save_book(conn, [("AAPL", 10, "100.00", None, "2026-12-14")], "500.00")

        checks = supervise.run_checks(
            cfg(), conn,
            authenticated=lambda: True,
            # AAPL still held; AMAT and TSLA sold today and still reported flat.
            live_positions=lambda: {"AAPL": 10, "AMAT": 0, "TSLA": 0},
            resolve=lambda _symbol: 1,
            slice_index=0,
        )
        reconciliation = next(c for c in checks if c.name == "reconciliation")
        self.assertEqual(reconciliation.status, "ok")

    def test_broker_checks_are_skipped_when_unauthenticated(self):
        # Reconciliation and conid resolution both need the gateway.
        # Running them against a dead session produces noise, not news.
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init_schema(conn)

        def must_not_run(*_a, **_k):
            raise AssertionError("broker was called while unauthenticated")

        checks = supervise.run_checks(
            cfg(), conn,
            authenticated=lambda: False,
            live_positions=must_not_run,
            resolve=must_not_run,
            slice_index=0,
        )
        names = [c.name for c in checks]
        self.assertIn("auth", names)
        self.assertNotIn("reconciliation", names)
        self.assertNotIn("conids", names)
        # And the run as a whole is a warning, not a failure.
        self.assertEqual(supervise.worst(checks), "warn")


class TestOutcome(unittest.TestCase):
    def test_any_failure_makes_the_run_a_failure(self):
        checks = [
            supervise.Check("a", "ok", ""),
            supervise.Check("b", "warn", ""),
            supervise.Check("c", "fail", ""),
        ]
        self.assertEqual(supervise.worst(checks), "fail")

    def test_warnings_alone_are_a_warning(self):
        checks = [supervise.Check("a", "ok", ""), supervise.Check("b", "warn", "")]
        self.assertEqual(supervise.worst(checks), "warn")

    def test_an_empty_run_is_not_silently_ok(self):
        # Zero checks means the supervisor did not run, which must not
        # look the same as a clean bill of health.
        self.assertEqual(supervise.worst([]), "fail")


class TestItNeverTrades(unittest.TestCase):
    def test_the_module_does_not_reach_the_order_path(self):
        # Structural, not behavioural: the supervisor is allowed to read
        # anything and change nothing. A future edit that imports the
        # order path should have to delete this test on purpose.
        import pathlib

        source = pathlib.Path("runner/supervise.py").read_text()
        for forbidden in ("place_limit_order", "place_order", "save_book",
                          "set_state", "log_fill", "trip("):
            self.assertNotIn(forbidden, source, f"supervisor must not call {forbidden}")
