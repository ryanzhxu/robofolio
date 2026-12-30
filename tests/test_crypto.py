"""runner/crypto.py against a stand-in for Kraken's paper engine.

Reply shapes were recorded from the real CLI v0.6.0 on the quant box.
"""

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from deploy import daily_digest
from runner import crypto, killswitch, store

DAY = 86400


def candles(closes):
    return [crypto.Candle(i * DAY, D(c), D(c), D(c)) for i, c in enumerate(closes)]


class FakeKraken:
    def __init__(self, closes, price=None):
        self.closes, self.price = closes, D(price or closes[-1])
        self.books, self.calls, self.fail = {}, [], None

    def __call__(self, *args):
        self.calls.append(args)
        if self.fail and self.fail in args:
            raise RuntimeError("kraken: simulated failure")
        if args[0] == "ohlc":
            rows = [{"time": i * DAY, "high": str(c), "low": str(c), "close": str(c)}
                    for i, c in enumerate([*self.closes, self.price])]
            return {"candles": rows, "last": rows[-2]["time"], "pair": "BTCUSD"}
        if args[1] == "init":
            if args[2] in self.books:
                raise RuntimeError(f"Workspace '{args[2]}' already exists.")
            self.books[args[2]] = {"USD": D(10000), "BTC": D(0)}
            return {}
        name = args[args.index("--workspace") + 1]
        if name not in self.books:
            raise RuntimeError(f"Workspace '{name}' not found.")
        book = self.books[name]
        if args[1] == "balance":
            return {"balances": {k: {"total": str(v)} for k, v in book.items() if v}}
        if args[1] == "status":
            return {"valuation_complete": True,
                    "current_value": book["USD"] + book["BTC"] * self.price}
        volume, sign = D(args[3]), 1 if args[1] == "buy" else -1
        price = self.price * (1 + sign * D("0.001"))
        cost = price * volume
        fee = cost * D("0.008")
        if sign == 1 and cost + fee > book["USD"]:
            raise RuntimeError("Insufficient USD balance")
        book["USD"] -= sign * cost + fee
        book["BTC"] += sign * volume
        return {"action": "market_order_filled", "trade_id": "PAPER-2",
                "price": price, "fee": fee, "cost": cost}

    def orders(self):
        return [(c[1], c[-1]) for c in self.calls if c[1] in ("buy", "sell")]


class TestRules(unittest.TestCase):
    def test_trend_keeps_its_state_inside_the_band(self):
        base = [100] * 200
        self.assertFalse(crypto.trend_target(candles(base + [102])))
        self.assertTrue(crypto.trend_target(candles(base + [104])))
        self.assertTrue(crypto.trend_target(candles(base + [104, 98])))
        self.assertFalse(crypto.trend_target(candles(base + [104, 96])))

    def test_breakout_enters_on_a_new_high_and_leaves_on_a_ten_day_low(self):
        base = [100] * 20
        self.assertFalse(crypto.breakout_target(candles(base + [100])))
        self.assertTrue(crypto.breakout_target(candles(base + [101])))
        self.assertTrue(crypto.breakout_target(candles(base + [101, 100])))
        self.assertFalse(crypto.breakout_target(candles(base + [101, 99])))

    def test_too_little_history_raises_rather_than_reading_as_cash(self):
        for rule in (crypto.trend_target, crypto.breakout_target):
            with self.assertRaises(ValueError):
                rule(candles([100] * 20))

    def test_todays_unfinished_candle_never_decides(self):
        done, price = crypto.fetch_candles(FakeKraken([100] * 201, price=500))
        self.assertEqual(price, D(500))
        self.assertFalse(crypto.trend_target(done))


class TestPaperOnly(unittest.TestCase):
    def test_only_paper_and_candles_and_no_inherited_credentials(self):
        seen = []

        def runner(argv, **kw):
            seen.append((argv, kw["env"]))
            return SimpleNamespace(returncode=0, stdout='{"a": 0.1}', stderr="")

        kraken = crypto.Kraken(Path("/k"), Path("/h"), runner)
        for command in ("order", "futures", "workspace", "withdraw"):
            with self.assertRaises(ValueError):
                kraken(command, "buy", "BTCUSD", "1")
        self.assertEqual(seen, [])
        self.assertEqual(kraken("paper", "balance"), {"a": D("0.1")})
        self.assertEqual(set(seen[0][1]), {"HOME", "PATH", "KRAKEN_NO_UPDATE_CHECK"})


class TestRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "crypto"

    def go(self, kraken, today="2026-12-30"):
        with contextlib.redirect_stdout(io.StringIO()):
            return crypto.run(kraken, self.root, today)

    def rows(self, book, sql):
        conn = sqlite3.connect(self.root / f"{book}.db")
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def test_first_run_buys_only_the_benchmark_when_both_rules_say_cash(self):
        kraken = FakeKraken([100] * 201)
        self.assertEqual(self.go(kraken), 0)
        self.assertEqual(kraken.orders(), [("buy", "btc-hold")])
        self.assertGreater(kraken.books["btc-hold"]["USD"], 0)
        self.assertLess(kraken.books["btc-hold"]["USD"], 100)

    def test_a_second_run_the_same_day_trades_nothing(self):
        kraken = FakeKraken([100] * 201)
        self.go(kraken)
        self.go(kraken)
        self.assertEqual(len(kraken.orders()), 1)

    def test_a_round_trip_records_its_loss_after_fees(self):
        kraken = FakeKraken([100] * 200 + [104])
        self.go(kraken)
        self.assertEqual(kraken.books["btc-200d"]["USD"] < 100, True)
        kraken.closes, kraken.price = kraken.closes + [90], D(90)
        self.go(kraken, "2026-12-31")
        self.assertEqual(kraken.books["btc-200d"]["BTC"], 0)
        (pnl,), = self.rows("btc-200d", "SELECT realized_pnl FROM fills WHERE side='SELL'")
        self.assertAlmostEqual(D(pnl), kraken.books["btc-200d"]["USD"] - 10000, places=6)

    def test_the_loss_limit_sells_and_stays_out_but_the_benchmark_holds(self):
        # Long on the last completed close while the live price has collapsed.
        kraken = FakeKraken([100] * 200 + [104])
        self.go(kraken)
        kraken.price = D(35)
        self.go(kraken, "2026-12-31")
        self.assertEqual(kraken.books["btc-200d"]["BTC"], 0)
        self.assertGreater(kraken.books["btc-hold"]["BTC"], 0)
        self.assertEqual(self.rows("btc-200d", "SELECT status FROM runs ORDER BY run_date"),
                         [("ok",), ("halted",)])
        before = len(kraken.orders())
        self.go(kraken, "2027-01-01")
        self.assertEqual(len(kraken.orders()), before)

    def test_one_failing_book_does_not_stop_the_others(self):
        kraken = FakeKraken([100] * 201)
        kraken.fail = "btc-200d"
        self.assertEqual(self.go(kraken), 1)
        self.assertEqual(self.rows("btc-200d", "SELECT status, equity FROM runs"),
                         [("degraded", None)])
        self.assertEqual(kraken.orders(), [("buy", "btc-hold")])

    def test_no_candles_degrades_every_book_and_places_nothing(self):
        kraken = FakeKraken([100] * 201)
        kraken.fail = "ohlc"
        self.assertEqual(self.go(kraken), 1)
        self.assertEqual(kraken.orders(), [])
        for book in crypto.BOOKS:
            self.assertEqual(self.rows(book.book, "SELECT status FROM runs"), [("degraded",)])

    def test_a_lost_workspace_is_an_error_not_a_fresh_ten_thousand(self):
        kraken = FakeKraken([100] * 201)
        self.go(kraken)
        kraken.books.clear()
        self.assertEqual(self.go(kraken, "2026-12-31"), 1)
        self.assertEqual(kraken.books, {})

    def test_a_first_run_that_died_after_creating_the_workspace_recovers(self):
        kraken = FakeKraken([100] * 201)
        kraken("paper", "init", "btc-200d")
        self.assertEqual(self.go(kraken), 0)

    def test_the_email_shows_each_book_without_the_quant_books_checks(self):
        self.go(FakeKraken([100] * 201))
        arms = daily_digest.simulated_arms(root=self.root)
        self.assertEqual([a["book"] for a in arms], ["btc-200d", "btc-20d", "btc-hold"])
        self.assertTrue(all(daily_digest._plausible_arm(a) for a in arms))
        self.assertEqual({a["supervisor_outcome"] for a in arms}, {None})
        json.dumps(arms)
        lines = daily_digest.scoreboard_section(arms, "2026-12-30")
        self.assertTrue(all(len(line) <= daily_digest.WIDTH for line in lines), lines)
        self.assertEqual(daily_digest.arms_alarm(arms, "2026-12-30"), "")

    def test_a_book_that_never_ran_is_flagged_in_the_email(self):
        arms = daily_digest.simulated_arms(root=self.root)
        self.assertIn("3 ARM(S) STALE", daily_digest.arms_alarm(arms, "2026-12-30"))


if __name__ == "__main__":
    unittest.main()
