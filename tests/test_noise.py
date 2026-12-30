"""runner/noise.py against recorded shapes of CoinGecko and Kraken."""

import contextlib
import io
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from runner import noise


class Web:
    def __init__(self):
        self.trending = [("DOGE", "0.20"), ("TAO", "153")]
        self.coins = {"XDG": "0.20", "TAO": "154", "XBT": "48500"}

    def __call__(self, url):
        if "coingecko" in url:
            return {"coins": [{"item": {"symbol": s, "data": {"price": float(p)}}}
                              for s, p in self.trending]}
        if url.endswith("AssetPairs"):
            return {"error": [], "result": {
                f"{c}USD": {"wsname": f"{c}/USD", "status": "online"} for c in self.coins}}
        return {"error": [], "result": {
            f"{c}USD": {"b": [p, "1"], "a": [p, "1"]} for c, p in self.coins.items()}}


class TestSources(unittest.TestCase):
    def test_kraken_names_are_translated_and_namesakes_and_unlisted_coins_dropped(self):
        web = Web()
        web.trending = [("DOGE", "0.20"), ("TAO", "3.50"), ("MAGMA", "7.27")]
        quotes = noise.fetch_quotes(web)
        self.assertEqual(noise.fetch_trending(quotes, web), ["DOGE"])
        self.assertEqual(quotes["BTC"].bid, D("48500"))

    def test_a_coin_is_held_only_while_it_trends(self):
        held = dict.fromkeys(("TAO", "KAS"))
        plan = noise.plan_coins(["TAO", "SUI", "TAO"], held)
        self.assertEqual((plan.sell, plan.buy), (("KAS",), ("SUI",)))


class TestRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "noise"
        self.web = Web()

    def go(self, today="2026-12-30"):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = noise.run(self.web, self.root, today)
        self.out = out.getvalue()
        return code

    def rows(self, sql):
        conn = sqlite3.connect(self.root / "noise-crypto.db")
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def holding(self):
        return [s for s, in self.rows("SELECT symbol FROM holdings ORDER BY symbol")]

    def cash(self):
        return D(self.rows("SELECT value FROM state WHERE key='cash'")[0][0])

    def test_a_thousand_of_each_and_nothing_on_a_repeat(self):
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.holding(), ["DOGE", "TAO"])
        self.assertAlmostEqual(self.cash(), D(8000), places=4)
        self.go()
        self.assertEqual(self.rows("SELECT status, actions_taken FROM runs"), [("ok", 0)])

    def test_cash_is_the_only_limit(self):
        self.web.trending = [(f"C{i}", "10") for i in range(15)]
        self.web.coins = {f"C{i}": "10" for i in range(15)}
        self.go()
        self.assertEqual(len(self.holding()), 10)
        self.assertGreaterEqual(self.cash(), 0)

    def test_a_round_trip_books_its_loss_after_costs(self):
        self.go()
        self.web.trending = [("TAO", "153")]
        self.go("2026-12-31")
        self.assertEqual(self.holding(), ["TAO"])
        (pnl,), = self.rows("SELECT realized_pnl FROM fills WHERE side='SELL'")
        self.assertLess(D(pnl), 0)
        self.assertAlmostEqual(self.cash(), 9000 + D(pnl), places=4)

    def test_an_empty_trending_list_trades_nothing(self):
        self.go()
        self.web.trending = []
        self.assertEqual(self.go("2026-12-31"), 1)
        self.assertEqual(self.holding(), ["DOGE", "TAO"])
        self.assertEqual(self.rows("SELECT status FROM runs ORDER BY run_date"),
                         [("ok",), ("degraded",)])

    def test_a_holding_with_no_price_is_kept_at_its_last_one(self):
        self.go()
        del self.web.coins["TAO"]
        self.assertEqual(self.go("2026-12-31"), 0)
        self.assertEqual(self.holding(), ["DOGE", "TAO"])
        self.assertIn("no price for TAO", self.out)

    def test_the_loss_limit_sells_everything_and_stays_out(self):
        self.web.trending = [(f"C{i}", "10") for i in range(10)]
        self.web.coins = {f"C{i}": "10" for i in range(10)}
        self.go()
        self.web.coins = {f"C{i}": "3" for i in range(10)}
        self.go("2026-12-31")
        self.assertEqual(self.holding(), [])
        self.go("2027-01-01")
        self.assertEqual(self.holding(), [])
        self.assertEqual(self.rows("SELECT status FROM runs ORDER BY run_date"),
                         [("ok",), ("halted",), ("halted",)])


if __name__ == "__main__":
    unittest.main()
