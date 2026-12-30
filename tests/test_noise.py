"""runner/noise.py against recorded shapes of its three public sources."""

import contextlib
import io
import sqlite3
import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from deploy import daily_digest
from runner import crypto, noise

WED = date(2026, 12, 30)
THU = date(2026, 12, 31)
SAT = date(2027, 1, 2)


def held(symbol, peak=0):
    return {symbol: noise.Holding(symbol, D(1), D(100), peak, D(100))}


class Web:
    """Stands in for ApeWisdom, CoinGecko and Kraken."""

    def __init__(self):
        self.mentions = [("MU", 226, 92), ("PLTR", 40, 10), ("NVDA", 131, 142)]
        self.trending = [("DOGE", "0.20"), ("TAO", "153")]
        self.coins = {"XDG": "0.20", "TAO": "154", "XBT": "48500"}
        self.count = None

    def __call__(self, url):
        if "apewisdom" in url:
            page = int(url.rsplit("/", 1)[1])
            size = 2
            rows = [{"ticker": t, "mentions": m, "mentions_24h_ago": b} for t, m, b in self.mentions]
            return {"count": self.count or len(rows), "pages": -(-len(rows) // size),
                    "results": rows[(page - 1) * size:page * size]}
        if "coingecko" in url:
            return {"coins": [{"item": {"symbol": s, "data": {"price": float(p)}}}
                              for s, p in self.trending]}
        if url.endswith("AssetPairs"):
            return {"error": [], "result": {
                f"{c}USD": {"wsname": f"{c}/USD", "status": "online"} for c in self.coins}}
        return {"error": [], "result": {
            f"{c}USD": {"b": [p, "1"], "a": [p, "1"]} for c, p in self.coins.items()}}


class TestPlans(unittest.TestCase):
    def test_the_biggest_jump_is_bought_first_and_a_steady_name_is_not(self):
        plan = noise.plan_stocks([("PLTR", 40, 10), ("MU", 226, 92), ("NVDA", 131, 142)], {})
        self.assertEqual(plan.buy, ("MU", "PLTR"))

    def test_a_few_people_doubling_is_not_a_crowd(self):
        self.assertEqual(noise.plan_stocks([("BB", 9, 0)], {}).buy, ())
        self.assertEqual(noise.plan_stocks([("BB", 10, 0)], {}).buy, ("BB",))

    def test_slang_and_malformed_tickers_are_never_bought(self):
        rows = [("DTE", 90, 1), ("AGI", 90, 1), ("A&token=x", 90, 1), ("", 90, 1), ("BRK.B", 90, 1)]
        self.assertEqual(noise.plan_stocks(rows, {}).buy, ("BRK.B",))

    def test_a_holding_is_sold_below_half_its_peak_and_kept_at_half(self):
        self.assertEqual(noise.plan_stocks([("MU", 50, 50)], held("MU", 100)).sell, ())
        self.assertEqual(noise.plan_stocks([("MU", 49, 50)], held("MU", 100)).sell, ("MU",))
        self.assertEqual(noise.plan_stocks([("X", 1, 1)], held("MU", 100)).sell, ("MU",))

    def test_the_peak_rises_with_the_chatter(self):
        self.assertEqual(noise.plan_stocks([("MU", 300, 9)], held("MU", 100)).peaks["MU"], 300)

    def test_a_coin_is_held_only_while_it_trends(self):
        plan = noise.plan_coins(["TAO", "SUI", "TAO"], {**held("TAO"), **held("KAS")})
        self.assertEqual((plan.sell, plan.buy), (("KAS",), ("SUI",)))


class TestSources(unittest.TestCase):
    def test_every_page_is_read(self):
        self.assertEqual(len(noise.fetch_mentions(Web())), 3)

    def test_a_short_mention_list_raises_rather_than_reading_as_silence(self):
        web = Web()
        web.count = 300
        with self.assertRaises(RuntimeError):
            noise.fetch_mentions(web)

    def test_kraken_names_are_translated_and_namesakes_and_unlisted_coins_dropped(self):
        web = Web()
        web.trending = [("DOGE", "0.20"), ("TAO", "3.50"), ("MAGMA", "7.27")]
        plan, prices = noise.coin_market(web)({})
        self.assertEqual(plan.buy, ("DOGE",))
        self.assertEqual(prices("BTC").bid, D("48500"))


class TestRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "noise"
        self.web = Web()
        self.prices = {"MU": D(100), "PLTR": D(50), "SPY": D(600)}

    def go(self, day=WED):
        quote = self.prices.get
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = noise.run({
                "noise-stock": noise.stock_market(quote, self.web),
                "noise-crypto": noise.coin_market(self.web),
                "spy-hold": noise.spy_market(quote),
            }, self.root, day)
        self.out = out.getvalue()
        return code

    def rows(self, book, sql):
        conn = sqlite3.connect(self.root / f"{book}.db")
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def holding(self, book):
        return [s for s, in self.rows(book, "SELECT symbol FROM holdings ORDER BY symbol")]

    def cash(self, book):
        return D(self.rows(book, "SELECT value FROM state WHERE key='cash'")[0][0])

    def test_first_run_buys_a_thousand_of_each_and_spy_with_everything(self):
        self.assertEqual(self.go(), 0, )
        self.assertEqual(self.holding("noise-stock"), ["MU", "PLTR"])
        self.assertEqual(self.holding("noise-crypto"), ["DOGE", "TAO"])
        self.assertAlmostEqual(self.cash("noise-stock"), D(8000), places=4)
        self.assertAlmostEqual(self.cash("noise-crypto"), D(8000), places=4)
        self.assertAlmostEqual(self.cash("spy-hold"), D(0), places=4)
        self.assertGreaterEqual(self.cash("spy-hold"), 0)

    def test_a_second_run_the_same_day_trades_nothing(self):
        self.go()
        self.go()
        for book in noise.BOOKS:
            self.assertEqual(self.rows(book.book, "SELECT actions_taken FROM runs"), [(0,)])

    def test_cash_is_the_only_limit(self):
        self.web.mentions = [(f"{a}{b}", 50, 1) for a in "QRS" for b in "ABCDE"]
        self.prices.update({t: D(10) for t, _, _ in self.web.mentions})
        self.go()
        self.assertEqual(len(self.holding("noise-stock")), 10)
        self.assertGreaterEqual(self.cash("noise-stock"), 0)

    def test_a_round_trip_books_its_loss_after_costs(self):
        self.go()
        self.web.mentions = [("PLTR", 40, 40)]
        self.web.trending = [("TAO", "153")]
        self.go(THU)
        self.assertEqual(self.holding("noise-stock"), ["PLTR"])
        self.assertEqual(self.holding("noise-crypto"), ["TAO"])
        for book in ("noise-stock", "noise-crypto"):
            (pnl,), = self.rows(book, "SELECT realized_pnl FROM fills WHERE side='SELL'")
            self.assertLess(D(pnl), 0)
            self.assertAlmostEqual(self.cash(book), 9000 + D(pnl), places=4)

    def test_a_failed_source_trades_nothing_and_leaves_the_other_books_running(self):
        self.go()
        self.web.count = 300
        self.assertEqual(self.go(THU), 1)
        self.assertEqual(self.holding("noise-stock"), ["MU", "PLTR"])
        status = "SELECT status FROM runs ORDER BY run_date DESC LIMIT 1"
        self.assertEqual(self.rows("noise-stock", status), [("degraded",)])
        self.assertEqual(self.rows("noise-crypto", status), [("ok",)])

    def test_a_holding_with_no_price_is_kept_at_its_last_one(self):
        self.go()
        del self.prices["MU"]
        self.web.mentions = [("PLTR", 40, 40)]
        self.assertEqual(self.go(THU), 0)
        self.assertEqual(self.holding("noise-stock"), ["MU", "PLTR"])
        self.assertIn("no price for MU", self.out)

    def test_a_quote_that_raises_skips_that_stock_only(self):
        def quote(symbol):
            if symbol == "MU":
                raise OSError("token=secret")
            return D(50)

        market = noise.stock_market(quote, self.web)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            _, prices = market({})
            self.assertIsNone(prices("MU"))
        self.assertNotIn("secret", out.getvalue())

    def test_the_loss_limit_sells_everything_and_stays_out(self):
        self.web.mentions = [(f"{a}{b}", 50, 1) for a in "QR" for b in "ABCDE"]
        self.prices.update({t: D(10) for t, _, _ in self.web.mentions})
        self.go()
        self.prices.update({t: D(3) for t, _, _ in self.web.mentions})
        self.prices["SPY"] = D(100)
        self.go(THU)
        self.assertEqual(self.holding("noise-stock"), [])
        self.assertEqual(self.holding("spy-hold"), ["SPY"])
        self.go(date(2027, 1, 4))
        self.assertEqual(self.holding("noise-stock"), [])
        self.assertEqual(self.rows("noise-stock", "SELECT status FROM runs ORDER BY run_date"),
                         [("ok",), ("halted",), ("halted",)])

    def test_on_a_saturday_only_the_coins_trade(self):
        self.go(SAT)
        self.assertEqual(self.rows("noise-stock", "SELECT status, equity FROM runs"),
                         [("skipped", None)])
        self.assertEqual(self.holding("noise-crypto"), ["DOGE", "TAO"])

    def test_the_email_shows_every_simulated_book_and_fits(self):
        self.go()
        arms = daily_digest.simulated_arms(noise.BOOKS, self.root)
        self.assertEqual([a["book"] for a in arms], ["noise-stock", "noise-crypto", "spy-hold"])
        self.assertTrue(all(daily_digest._plausible_arm(a) for a in arms))
        lines = daily_digest.scoreboard_section(arms, WED.isoformat())
        self.assertTrue(all(len(line) <= daily_digest.WIDTH for line in lines), lines)
        self.assertEqual(daily_digest.arms_alarm(arms, WED.isoformat()), "")

    def test_no_two_simulated_books_share_a_name(self):
        names = [b.book for b in (*crypto.BOOKS, *noise.BOOKS)]
        self.assertEqual(len(names), len(set(names)))


if __name__ == "__main__":
    unittest.main()
