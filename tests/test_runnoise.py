"""runner/runnoise.py: two noise books sharing the quant book's account."""

import contextlib
import datetime
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from deploy import daily_digest
from runner import broker, config, crypto, killswitch, noise, run, runnoise, store

WED, THU, FRI = (datetime.date(2026, 12, d) for d in (16, 17, 18))
SATURDAY = datetime.date(2026, 12, 19)
STOCK, SPY = runnoise.BOOKS


class TestPlan(unittest.TestCase):
    def test_the_biggest_jump_is_bought_first_and_a_steady_name_is_not(self):
        plan = runnoise.plan_stocks([("PLTR", 40, 10), ("MU", 226, 92), ("NVDA", 131, 142)], {})
        self.assertEqual(plan.buy, ("MU", "PLTR"))

    def test_a_few_people_doubling_is_not_a_crowd(self):
        self.assertEqual(runnoise.plan_stocks([("BB", 9, 0)], {}).buy, ())
        self.assertEqual(runnoise.plan_stocks([("BB", 10, 0)], {}).buy, ("BB",))

    def test_slang_malformed_and_share_class_tickers_are_never_bought(self):
        rows = [(t, 90, 1) for t in ("DTE", "AGI", "A&token=x", "", "BRK.B", "BRK-B", "BRK B", "MU")]
        self.assertEqual(runnoise.plan_stocks(rows, {}).buy, ("MU",))

    def test_a_holding_is_sold_below_half_its_peak_and_kept_at_half(self):
        self.assertEqual(runnoise.plan_stocks([("MU", 50, 50)], {"MU": 100}).sell, ())
        self.assertEqual(runnoise.plan_stocks([("MU", 49, 50)], {"MU": 100}).sell, ("MU",))
        self.assertEqual(runnoise.plan_stocks([("X", 1, 1)], {"MU": 100}).sell, ("MU",))

    def test_the_peak_rises_with_the_chatter(self):
        self.assertEqual(runnoise.plan_stocks([("MU", 300, 9)], {"MU": 100}).peaks["MU"], 300)

    def test_a_short_mention_list_raises_rather_than_reading_as_silence(self):
        body = {"count": 300, "pages": 1,
                "results": [{"ticker": "MU", "mentions": 9, "mentions_24h_ago": None}]}
        with self.assertRaises(RuntimeError):
            runnoise.fetch_mentions(lambda _url: body)


class Account:
    """One paper account. Orders fill in full at the quote unless told not to."""

    def __init__(self):
        self.held, self.trades, self.orders, self.late = {}, [], [], set()
        self.prices = {"MU": D(100), "PLTR": D(50), "SPY": D(600)}
        self.pending = []

    def place(self, symbol, side, quantity, limit, ref):
        self.orders.append((symbol, side, quantity, limit))
        if symbol in self.late:
            self.pending.append((symbol, side, quantity, ref))
        else:
            self.fill(symbol, side, quantity, ref)
        return broker.OrderResult(True, "id", 0, "ok")

    def fill(self, symbol, side, quantity, ref):
        self.held[symbol] = self.held.get(symbol, 0) + (quantity if side == "BUY" else -quantity)
        self.trades.append(broker.Trade(
            symbol=symbol, side=side, quantity=D(quantity), price=self.prices[symbol], time="",
            exchange="", commission=D(1), order_ref=ref))

    def fill_late(self):
        for order in self.pending:
            self.fill(*order)
        self.pending = []


class TestArms(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.account = Account()
        self.mentions = [("MU", 226, 92), ("PLTR", 40, 10)]
        self.logs = []
        self.quant = replace(
            config.load_config({}), account_id="U1", dry_run=False, book="quant",
            db_path=str(self.root / "quant.db"),
            peer_db_paths=tuple(str(a.db_path(self.root)) for a in runnoise.BOOKS),
        )
        # The quant book, already holding ten MU of its own.
        conn = self.conn(self.quant.db_path)
        store.save_book(conn, [("MU", 10, "90", None, "2026-12-01")], "50000")
        self.account.held["MU"] = 10

    def conn(self, path):
        conn = store.connect(str(path))
        self.addCleanup(conn.close)
        store.init_schema(conn)
        return conn

    def getter(self, _url):
        return {"count": len(self.mentions), "pages": 1, "results": [
            {"ticker": t, "mentions": m, "mentions_24h_ago": b} for t, m, b in self.mentions]}

    def wired(self, cfg):
        account = self.account

        def unused(*_a, **_k):
            raise AssertionError("unused dependency")

        return run.Deps(
            conn=self.conn(cfg.db_path), authenticated=lambda: True, accounts=lambda: ["U1"],
            live_positions=lambda: dict(account.held), fills=lambda: list(account.trades),
            screen=unused, entry=unused, quote=unused, live_quote=account.prices.get,
            place_order=account.place, log=self.logs.append,
            now=lambda: datetime.datetime(2026, 12, 16, 10, 50), sleep=lambda _s: None,
        )

    def go(self, arm=STOCK, day=WED):
        cfg = runnoise.arm_config(self.quant, arm, self.root)
        return runnoise.execute(self.wired(cfg), cfg, arm, day, self.getter)

    def book(self, arm=STOCK):
        cfg = runnoise.arm_config(self.quant, arm, self.root)
        bk = run.load_book(self.conn(cfg.db_path), cfg)
        return bk.uninvested, {p.symbol: p.quantity for p in bk.positions}

    def quant_reconciles(self):
        bk = run.load_book(self.conn(self.quant.db_path), self.quant)
        return run._agrees_with_broker(self.wired(self.quant), self.quant, bk)

    def test_both_books_buy_and_the_quant_book_still_reconciles(self):
        self.assertEqual(self.go().status, "ok", self.logs)
        self.assertEqual(self.go(SPY).status, "ok", self.logs)
        self.assertEqual(self.book(), (D(10000 - 900 - 950 - 2), {"MU": 9, "PLTR": 19}))
        self.assertEqual(self.book(SPY)[1], {"SPY": 16})
        self.assertEqual(self.account.held["MU"], 19)
        self.assertTrue(self.quant_reconciles())

    def test_a_repeat_the_same_day_orders_nothing(self):
        self.go()
        before = len(self.account.orders)
        self.assertEqual(self.go().status, "ok")
        self.assertEqual(len(self.account.orders), before)

    def test_a_sale_takes_only_its_own_shares_from_the_shared_account(self):
        self.go()
        self.mentions = [("PLTR", 40, 40)]
        self.assertEqual(self.go(day=THU).status, "ok", self.logs)
        self.assertEqual(self.account.orders[-1][:3], ("MU", "SELL", 9))
        self.assertEqual(self.account.held["MU"], 10)
        self.assertTrue(self.quant_reconciles())

    def test_the_peak_survives_between_days(self):
        self.go()
        self.mentions = [("PLTR", 40, 40), ("MU", 114, 226)]
        self.go(day=THU)
        self.assertIn("MU", self.book()[1])
        self.mentions = [("PLTR", 40, 40), ("MU", 112, 114)]
        self.go(day=FRI)
        self.assertNotIn("MU", self.book()[1])

    def settle(self):
        cfg = runnoise.arm_config(self.quant, STOCK, self.root)
        runnoise.settle(self.wired(cfg), cfg)

    def test_a_sale_that_fills_late_is_settled_before_the_quant_book_looks(self):
        self.go()
        self.mentions = [("PLTR", 40, 40)]
        self.account.late = {"MU"}
        self.go(day=THU)
        self.account.fill_late()
        self.assertFalse(self.quant_reconciles())
        self.settle()
        self.assertEqual(self.book(), (D(10000 - 950 - 3), {"PLTR": 19}))
        self.assertTrue(self.quant_reconciles())

    def test_a_buy_that_fills_late_is_repriced(self):
        self.account.late = {"PLTR"}
        self.go()
        self.account.fill_late()
        self.settle()
        self.assertEqual(self.book(), (D(10000 - 900 - 950 - 2), {"MU": 9, "PLTR": 19}))
        self.assertTrue(self.quant_reconciles())

    def test_a_buy_that_never_fills_is_unbooked_after_the_close(self):
        self.account.late = {"PLTR"}
        self.go()
        self.assertFalse(self.quant_reconciles())
        self.settle()
        self.assertEqual(self.book(), (D(10000 - 900 - 1), {"MU": 9}))
        self.assertTrue(self.quant_reconciles())
        self.settle()
        self.assertEqual(self.book(), (D(10000 - 900 - 1), {"MU": 9}))

    def test_an_empty_trade_list_alone_never_unbooks_shares_the_broker_holds(self):
        self.go()
        before = self.book()
        self.account.trades = []
        self.account.held["PLTR"] += 1
        self.settle()
        self.assertEqual(self.book(), before)

    def test_cash_is_the_only_limit_and_never_goes_negative(self):
        self.mentions = [(f"{a}{b}", 50, 1) for a in "QRS" for b in "ABCDE"]
        self.account.prices.update({t: D(7) for t, _, _ in self.mentions})
        self.assertEqual(self.go().status, "ok", self.logs)
        cash, held = self.book()
        self.assertGreaterEqual(len(held), 10)
        self.assertGreaterEqual(cash, 0)

    def test_a_share_dearer_than_a_position_is_passed_over(self):
        self.account.prices["MU"] = D(1200)
        self.go()
        self.assertEqual(list(self.book()[1]), ["PLTR"])

    def test_shares_nobody_claims_stop_the_book_before_it_orders(self):
        self.account.held["TSLA"] = 5
        self.assertEqual(self.go().status, "halted")
        self.assertEqual(self.account.orders, [])

    def test_a_failed_mention_list_orders_nothing(self):
        self.go()
        before = len(self.account.orders)
        self.getter = mock.Mock(side_effect=OSError("down"))
        self.assertEqual(self.go(day=THU).status, "degraded")
        self.assertEqual(len(self.account.orders), before)

    def test_the_loss_limit_sells_what_it_owns_and_then_stays_out(self):
        self.mentions = [(f"Q{b}", 50, 1) for b in "ABCDEFGHIJ"]
        self.account.prices.update({t: D(10) for t, _, _ in self.mentions})
        self.go()
        self.account.prices.update({t: D(3) for t, _, _ in self.mentions})
        self.assertEqual(self.go(day=THU).status, "halted")
        self.assertEqual(self.book()[1], {})
        self.assertEqual(self.account.held["MU"], 10)
        self.assertTrue(self.quant_reconciles())
        before = len(self.account.orders)
        self.assertEqual(self.go(day=FRI).status, "halted")
        self.assertEqual(len(self.account.orders), before)

    def test_spy_is_held_through_a_crash(self):
        self.go(SPY)
        self.account.prices["SPY"] = D(100)
        self.assertEqual(self.go(SPY, THU).status, "ok")
        self.assertEqual(self.book(SPY)[1], {"SPY": 16})

    def test_a_shut_market_is_skipped(self):
        self.assertEqual(self.go(day=SATURDAY).status, "skipped")

    def test_the_email_has_a_row_for_each(self):
        for arm in runnoise.BOOKS:
            self.go(arm)
        arms = daily_digest.box_arms(runnoise.BOOKS, self.root)
        self.assertEqual([a["book"] for a in arms], ["noise-stock", "spy-hold"])
        self.assertTrue(all(daily_digest._plausible_arm(a) for a in arms))
        json.dumps(arms)
        lines = daily_digest.scoreboard_section(arms, WED.isoformat())
        self.assertTrue(all(len(line) <= daily_digest.WIDTH for line in lines), lines)
        self.assertEqual(daily_digest.arms_alarm(arms, WED.isoformat()), "")

    def test_no_two_books_share_a_name(self):
        names = [b.book for b in (*crypto.BOOKS, *runnoise.BOOKS, noise.COINS)]
        self.assertEqual(len(names), len(set(names)))


class TestWire(unittest.TestCase):
    """2026-12-30: spy-hold ran seconds after noise-stock's twelve fills, was
    shown the holdings from before them, and refused to trade."""

    def test_positions_are_refreshed_before_every_read_and_a_failure_is_survived(self):
        calls = []

        def post(url, _payload):
            calls.append(url)
            raise OSError("down")

        cfg = replace(config.load_config({}), account_id="U1", gateway_base="g", book="spy-hold")
        base = mock.Mock(live_positions=lambda: calls.append("read") or {"MU": 1})
        deps = run.Deps(**{f: getattr(base, f) for f in (
            "conn", "authenticated", "accounts", "live_positions", "fills", "screen", "entry",
            "quote", "live_quote", "place_order")}, log=lambda _m: None)
        with mock.patch.object(run, "_wire", return_value=deps), \
                mock.patch.object(broker.refresh_positions, "__kwdefaults__", {"poster": post}):
            wired = runnoise._wire(None, cfg)
            self.assertEqual(wired.live_positions(), {"MU": 1})
            self.assertEqual(calls, ["g/portfolio/U1/positions/invalidate", "read"])


class TestMain(unittest.TestCase):
    def main(self, argv, env):
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(runnoise, "_wire", side_effect=AssertionError("wired")), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.redirect_stdout(io.StringIO()), \
                tempfile.TemporaryDirectory() as root:
            return runnoise.main(argv, Path(root) / "noise"), err.getvalue()

    def test_it_refuses_to_run_while_the_quant_book_does_not_list_it(self):
        code, err = self.main([], {"ROBOFOLIO_DB_PATH": "/x/quant.db", "ROBOFOLIO_BOOK": "quant"})
        self.assertEqual(code, 1)
        self.assertIn("ROBOFOLIO_PEER_DB_PATHS", err)

    def test_an_unknown_flag_is_refused(self):
        self.assertEqual(self.main(["--once"], {})[0], 2)


if __name__ == "__main__":
    unittest.main()
