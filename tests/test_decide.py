import datetime
import unittest
from decimal import Decimal

from runner import book, config, decide
from runner.signals import EntrySignal


def sig(symbol: str, assessment: str) -> EntrySignal:
    return EntrySignal(
        symbol=symbol,
        assessment=assessment,
        current_price=None,
        invalidation_level=None,
        reason="test signal",
    )


def cfg(**overrides):
    defaults = dict(
        account_id="U123456",
        allocation_usd=Decimal("10000"),
        per_position_usd=Decimal("2000"),
        max_positions=5,
        drawdown_limit=Decimal("0.10"),
        gateway_base="https://localhost:5000/v1/api",
        signals_base="https://finance-api.rxlab.workers.dev",
        db_path=":memory:",
        dry_run=True,
        limit_slippage=Decimal("0.002"),
        entry_support_band=Decimal("0.03"),
        min_share_price=Decimal("0"),
        take_profit=Decimal("0.05"),
        max_hold_days=90,
        healthcheck_url=None,
        finnhub_key=None,
    )
    defaults.update(overrides)
    return config.Config(**defaults)


def empty_book() -> book.Book:
    return book.Book(uninvested=Decimal("10000"), positions=())


def book_holding(symbol: str, invalidation: Decimal | None = None) -> book.Book:
    position = book.Position(
        symbol=symbol,
        quantity=10,
        entry_price=Decimal("300.00"),
        invalidation_level=invalidation,
        opened_at="2026-11-01",
    )
    return book.Book(uninvested=Decimal("7000"), positions=(position,))


def book_with_n_positions(n: int) -> book.Book:
    positions = tuple(
        book.Position(
            symbol=f"SYM{i}",
            quantity=1,
            entry_price=Decimal("100.00"),
            invalidation_level=None,
            opened_at="2026-11-01",
        )
        for i in range(n)
    )
    return book.Book(uninvested=Decimal("0"), positions=positions)


class TestAssessSet(unittest.TestCase):
    def test_assess_set_is_held_union_screened_without_duplicates(self):
        self.assertEqual(decide.assess_set(["AAPL"], ["AAPL", "MSFT"]), ["AAPL", "MSFT"])

    def test_assess_set_keeps_held_names_that_left_the_screen(self):
        self.assertIn("XOM", decide.assess_set(["XOM"], ["AAPL"]))

    def test_assess_set_preserves_the_screeners_rank_order(self):
        # Sorting would replace selection by opportunity_score with
        # selection by ticker spelling, and the cap binds on nearly every
        # active day, so this decides which opens get taken.
        ranked = ["NVDA", "GOOGL", "XOM", "META", "MSFT", "MRK", "UNH", "JPM", "AAPL", "AVGO"]
        self.assertEqual(decide.assess_set([], ranked), ranked)

    def test_assess_set_puts_unranked_holdings_before_the_ranked_candidates(self):
        self.assertEqual(
            decide.assess_set(["XOM", "KO"], ["NVDA", "AAPL"]),
            ["XOM", "KO", "NVDA", "AAPL"],
        )

    def test_assess_set_does_not_duplicate_a_held_name_that_is_also_screened(self):
        self.assertEqual(
            decide.assess_set(["AAPL", "XOM"], ["NVDA", "AAPL"]),
            ["XOM", "NVDA", "AAPL"],
        )

    def test_assess_set_drops_a_repeated_screener_row(self):
        self.assertEqual(decide.assess_set([], ["NVDA", "AAPL", "NVDA"]), ["NVDA", "AAPL"])


class TestSizePosition(unittest.TestCase):
    def test_size_position_floors_to_whole_shares(self):
        self.assertEqual(decide.size_position(Decimal("2000"), Decimal("355.00")), 5)

    def test_size_position_returns_zero_when_price_exceeds_allocation(self):
        self.assertEqual(decide.size_position(Decimal("2000"), Decimal("2500.00")), 0)

    def test_size_position_returns_zero_for_zero_price(self):
        self.assertEqual(decide.size_position(Decimal("2000"), Decimal("0")), 0)

    def test_size_position_returns_zero_for_negative_price(self):
        self.assertEqual(decide.size_position(Decimal("2000"), Decimal("-5.00")), 0)


class TestDecide(unittest.TestCase):
    def test_buy_now_opens_a_position(self):
        a = decide.decide(sig("AAPL", "buy_now"), empty_book(), cfg(), Decimal("355.00"))
        self.assertEqual((a.kind, a.quantity), ("open", 5))

    def test_buy_now_is_a_noop_when_already_held(self):
        # Priced below the take-profit target on purpose. At 355 against a
        # 300 entry this position is 18% up and the take-profit exit fires,
        # which is correct but tests a different thing.
        a = decide.decide(sig("AAPL", "buy_now"), book_holding("AAPL"), cfg(), Decimal("305.00"))
        self.assertEqual(a.kind, "none")

    def test_buy_now_is_a_noop_at_the_position_cap(self):
        a = decide.decide(sig("NEW", "buy_now"), book_with_n_positions(5), cfg(), Decimal("10.00"))
        self.assertEqual(a.kind, "none")

    def test_buy_now_is_skipped_when_one_share_costs_more_than_the_allocation(self):
        a = decide.decide(sig("BRK-B", "buy_now"), empty_book(), cfg(), Decimal("2500.00"))
        self.assertEqual(a.kind, "none")

    def test_avoid_closes_a_held_position(self):
        a = decide.decide(sig("AAPL", "avoid"), book_holding("AAPL"), cfg(), Decimal("355.00"))
        self.assertEqual((a.kind, a.quantity), ("close", 10))

    def test_avoid_is_a_noop_when_not_held(self):
        self.assertEqual(decide.decide(sig("AAPL", "avoid"), empty_book(), cfg(), Decimal("355")).kind, "none")

    def test_non_acting_assessments_do_nothing(self):
        for a in [
            "wait_for_pullback",
            "wait_for_breakout_confirmation",
            "short_term_trade_only",
            "long_term_investment_candidate",
        ]:
            self.assertEqual(decide.decide(sig("AAPL", a), empty_book(), cfg(), Decimal("355")).kind, "none")

    def test_unknown_assessment_never_trades_and_says_so(self):
        # Review Focus #1
        a = decide.decide(sig("AAPL", "teleport_now"), empty_book(), cfg(), Decimal("355"))
        self.assertEqual(a.kind, "none")
        self.assertIn("unrecognised", a.reason.lower())

    def test_missing_price_never_trades(self):
        # Review Focus #2
        a = decide.decide(sig("AAPL", "buy_now"), empty_book(), cfg(), None)
        self.assertEqual(a.kind, "none")

    def test_breached_invalidation_level_closes_the_position(self):
        bk = book_holding("AAPL", invalidation=Decimal("300"))
        a = decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("299.99"))
        self.assertEqual(a.kind, "close")


class TestLoadConfig(unittest.TestCase):
    def test_dry_run_defaults_to_true(self):
        self.assertTrue(config.load_config({}).dry_run)

    def test_dry_run_is_false_only_for_the_exact_string_false(self):
        self.assertFalse(config.load_config({"ROBOFOLIO_DRY_RUN": "false"}).dry_run)
        self.assertTrue(config.load_config({"ROBOFOLIO_DRY_RUN": "False"}).dry_run)
        self.assertTrue(config.load_config({"ROBOFOLIO_DRY_RUN": "0"}).dry_run)

    def test_the_signals_base_default_is_the_owned_hostname(self):
        # The box's ~/.env does not set ROBOFOLIO_SIGNALS_BASE, so this
        # default *is* production. Nothing else pinned it, which is how it
        # could have been changed silently.
        self.assertEqual(
            config.load_config({}).signals_base, "https://api.stock.ryanxu.dev"
        )

    def test_an_empty_signals_base_falls_back_to_the_default(self):
        # A CI job that exports the variable unconditionally passes "".
        # Treating that as a real value would point every request at a
        # hostless URL and degrade the run on an unexplained screener
        # failure.
        out = config.load_config({"ROBOFOLIO_SIGNALS_BASE": ""})
        self.assertEqual(out.signals_base, "https://api.stock.ryanxu.dev")

    def test_the_signals_base_is_overridable_from_the_environment(self):
        # The override is the rollback path if the custom domain ever fails:
        # workers.dev still answers, and switching back is an ~/.env edit
        # with no redeploy.
        out = config.load_config({"ROBOFOLIO_SIGNALS_BASE": "https://example.test"})
        self.assertEqual(out.signals_base, "https://example.test")

    def test_peer_db_paths_defaults_to_empty(self):
        self.assertEqual(config.load_config({}).peer_db_paths, ())

    def test_peer_db_paths_splits_on_commas_and_strips(self):
        cfg = config.load_config({"ROBOFOLIO_PEER_DB_PATHS": "/a/x.db, /b/y.db"})
        self.assertEqual(cfg.peer_db_paths, ("/a/x.db", "/b/y.db"))

    def test_peer_arms_defaults_to_empty(self):
        self.assertEqual(config.load_config({}).peer_arms, ())

    def test_peer_arms_splits_on_commas_and_strips(self):
        cfg = config.load_config(
            {"ROBOFOLIO_PEER_ARMS": "signal-host:signal, quant-host:quant"}
        )
        self.assertEqual(cfg.peer_arms, ("signal-host:signal", "quant-host:quant"))

    def test_an_empty_peer_arms_falls_back_to_no_peers(self):
        # Same "exported but empty" hazard as signals_base and
        # peer_db_paths: a shell that exports the variable unconditionally
        # must not be read as one peer named "".
        cfg = config.load_config({"ROBOFOLIO_PEER_ARMS": ""})
        self.assertEqual(cfg.peer_arms, ())

    def test_deadman_host_defaults_to_empty(self):
        self.assertEqual(config.load_config({}).deadman_host, "")

    def test_deadman_host_is_read_from_the_environment(self):
        cfg = config.load_config({"ROBOFOLIO_DEADMAN_HOST": "quant-host"})
        self.assertEqual(cfg.deadman_host, "quant-host")

    def test_an_empty_deadman_host_falls_back_to_unset(self):
        cfg = config.load_config({"ROBOFOLIO_DEADMAN_HOST": ""})
        self.assertEqual(cfg.deadman_host, "")


if __name__ == "__main__":
    unittest.main()


class TestCrossTheSpread(unittest.TestCase):
    """Limits are placed *through* the quote so they can actually fill.

    A limit at the quote is not a price anyone is offering -- a buy fills
    against the ask, and the quote is a last trade from a different venue.
    Every run before this priced at the quote and nothing ever filled.
    """

    def test_a_buy_limit_sits_above_the_quote(self):
        self.assertEqual(decide.buy_limit(Decimal("100"), Decimal("0.002")), Decimal("100.200"))

    def test_a_sell_limit_sits_below_the_quote(self):
        self.assertEqual(decide.sell_limit(Decimal("100"), Decimal("0.002")), Decimal("99.800"))

    def test_zero_slippage_leaves_the_price_alone(self):
        # The escape hatch: ROBOFOLIO_LIMIT_SLIPPAGE=0 restores the old
        # behaviour exactly, without a code change.
        self.assertEqual(decide.buy_limit(Decimal("100"), Decimal("0")), Decimal("100"))
        self.assertEqual(decide.sell_limit(Decimal("100"), Decimal("0")), Decimal("100"))

    def test_an_open_is_priced_through_the_quote(self):
        a = decide.decide(sig("AAPL", "buy_now"), empty_book(), cfg(), Decimal("100"))
        self.assertEqual(a.kind, "open")
        self.assertGreater(a.limit_price, Decimal("100"))

    def test_an_open_is_sized_against_the_limit_not_the_quote(self):
        # 2000 / 100 = 20 shares at the quote, but the budget has to hold
        # at the worst price the order can fill at: 2000 / 100.2 = 19.
        a = decide.decide(
            sig("AAPL", "buy_now"),
            empty_book(),
            cfg(per_position_usd=Decimal("2000"), limit_slippage=Decimal("0.002")),
            Decimal("100"),
        )
        self.assertEqual(a.quantity, 19)
        self.assertLessEqual(a.quantity * a.limit_price, Decimal("2000"))

    def test_an_avoid_exit_is_priced_below_the_quote(self):
        a = decide.decide(sig("AAPL", "avoid"), book_holding("AAPL"), cfg(), Decimal("100"))
        self.assertEqual(a.kind, "close")
        self.assertLess(a.limit_price, Decimal("100"))

    def test_an_invalidation_exit_is_priced_below_the_quote(self):
        # An exit that does not fill is worse than an entry that does not:
        # the position stays on while the strategy is asking to be out.
        bk = book_holding("AAPL", invalidation=Decimal("300"))
        a = decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("299"))
        self.assertEqual(a.kind, "close")
        self.assertLess(a.limit_price, Decimal("299"))


class TestCostFloors(unittest.TestCase):
    """Two cost controls, both of which only ever refuse to open.

    Turnover and per-trade cost, not signal quality, are what destroy
    high-frequency equity strategies -- measured independently by
    Novy-Marx & Velikov (cost drag ~= 100bp x monthly one-sided turnover,
    with almost nothing surviving above 50%) and by Frazzini, Israel &
    Moskowitz (per-trade impact flat at 18-24bp while annual drag ranges
    1.46% to 6.75% purely on turnover). Both measured institutions, who
    pay no per-order minimum at all.
    """

    def test_a_cheap_stock_is_not_opened(self):
        # At ~$2,000 a position the commission floor is already ~5bp a
        # side; a penny tick on a $12 stock adds ~4bp more each way.
        a = decide.decide(
            sig("F", "buy_now"), empty_book(), cfg(min_share_price=Decimal("20")), Decimal("11.91")
        )
        self.assertEqual(a.kind, "none")
        self.assertIn("cost floor", a.reason)

    def test_a_stock_at_the_floor_is_opened(self):
        a = decide.decide(
            sig("T", "buy_now"), empty_book(), cfg(min_share_price=Decimal("20")), Decimal("20.00")
        )
        self.assertEqual(a.kind, "open")

    def test_the_floor_never_traps_a_held_position(self):
        # Exits are exempt on purpose: a position that got cheaper is
        # exactly the one that may need to be sold.
        bk = book_holding("F", invalidation=Decimal("15"))
        a = decide.decide(
            sig("F", "avoid"), bk, cfg(min_share_price=Decimal("20")), Decimal("11.91")
        )
        self.assertEqual(a.kind, "close")

    def test_an_invalidation_exit_also_ignores_the_floor(self):
        bk = book_holding("F", invalidation=Decimal("15"))
        a = decide.decide(
            sig("F", "wait_for_pullback"), bk, cfg(min_share_price=Decimal("20")), Decimal("14.00")
        )
        self.assertEqual(a.kind, "close")


class TestRealExits(unittest.TestCase):
    """The three exits, and why they had to exist.

    Before these, the only ways out were an invalidation level sitting
    13-27% below entry and an `avoid` assessment that has never once been
    returned in any observed run -- not in 193 logged decisions, not in a
    435-name sweep. A position was, in practice, permanent. A strategy
    that buys a dip expecting reversion and does nothing when reversion
    arrives is not the strategy it claims to be.
    """

    def today(self):
        return datetime.date(2026, 11, 17)

    def test_reaching_the_target_closes_the_position(self):
        # entry 300, 5% target = 315
        bk = book_holding("AAPL")
        a = decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("315"), self.today())
        self.assertEqual(a.kind, "close")
        self.assertIn("take profit", a.reason)

    def test_just_below_the_target_holds(self):
        bk = book_holding("AAPL")
        a = decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("314.99"), self.today())
        self.assertEqual(a.kind, "none")

    def test_the_exit_crosses_the_spread_like_every_other_exit(self):
        bk = book_holding("AAPL")
        a = decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("320"), self.today())
        self.assertLess(a.limit_price, Decimal("320"))

    def test_the_stop_wins_when_both_bands_are_breached_in_one_session(self):
        # A gap through both: getting out matters more than the label.
        bk = book_holding("AAPL", invalidation=Decimal("330"))
        a = decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("325"), self.today())
        self.assertEqual(a.kind, "close")
        self.assertIn("invalidation", a.reason)

    def test_a_position_at_the_maximum_hold_is_closed(self):
        bk = book_holding("AAPL")  # opened_at 2026-11-01
        a = decide.decide(
            sig("AAPL", "wait_for_pullback"), bk, cfg(max_hold_days=10),
            Decimal("300"), datetime.date(2026, 11, 11),
        )
        self.assertEqual(a.kind, "close")
        self.assertIn("maximum", a.reason)

    def test_a_younger_position_is_left_alone(self):
        bk = book_holding("AAPL")
        a = decide.decide(
            sig("AAPL", "wait_for_pullback"), bk, cfg(max_hold_days=10),
            Decimal("300"), datetime.date(2026, 11, 9),
        )
        self.assertEqual(a.kind, "none")

    def test_an_unreadable_opened_at_does_not_reset_the_clock(self):
        # None rather than 0: treating it as "opened today" would make the
        # maximum-hold exit permanently unreachable, which is the exact
        # failure this exit exists to prevent.
        self.assertIsNone(decide.held_days("not a date", self.today()))
        self.assertIsNone(decide.held_days("", self.today()))

    def test_held_days_counts_calendar_days(self):
        self.assertEqual(decide.held_days("2026-11-01T10:00:00", datetime.date(2026, 11, 11)), 10)

    def test_both_exits_can_be_switched_off(self):
        # Zero restores the previous behaviour exactly, with no code change.
        bk = book_holding("AAPL")
        a = decide.decide(
            sig("AAPL", "wait_for_pullback"), bk,
            cfg(take_profit=Decimal("0"), max_hold_days=0), Decimal("999"), self.today(),
        )
        self.assertEqual(a.kind, "none")

    def test_the_exits_do_not_fire_on_something_not_held(self):
        a = decide.decide(sig("AAPL", "wait_for_pullback"), empty_book(), cfg(), Decimal("999"), self.today())
        self.assertEqual(a.kind, "none")

    def test_a_missing_clock_disables_only_the_hold_exit(self):
        # decide stays callable without a date; take-profit still works.
        bk = book_holding("AAPL")
        self.assertEqual(
            decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("320")).kind, "close"
        )

    def test_the_target_is_measured_from_entry_not_from_the_quote(self):
        self.assertEqual(
            decide.take_profit_price(Decimal("300"), Decimal("0.05")), Decimal("315.00")
        )
