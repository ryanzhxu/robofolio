import unittest
from decimal import Decimal

from runner import signals

SCREEN_FIXTURE = {"results": [{"rank": 1, "symbol": "AMZN"}, {"rank": 2, "symbol": "AAPL"}]}
ENTRY_FIXTURE = {
    "current_price": 347.10,
    "invalidation_level": 257.85,
    "entry_assessment": "buy_now",
    "reason": "RSI 61",
}


class TestFetchScreen(unittest.TestCase):
    def test_fetch_screen_returns_symbols_in_rank_order(self):
        out = signals.fetch_screen("http://x", "SP500", 5, poster=lambda *a, **k: SCREEN_FIXTURE)
        self.assertEqual(out, ["AMZN", "AAPL"])

    def test_fetch_screen_posts_universe_and_limit_to_the_screen_endpoint(self):
        captured = {}

        def poster(url, payload, **k):
            captured["url"] = url
            captured["payload"] = payload
            return SCREEN_FIXTURE

        signals.fetch_screen("http://x", "SP500", 5, poster=poster)
        self.assertEqual(captured["url"], "http://x/screen/opportunities")
        self.assertEqual(captured["payload"], {"universe": "SP500", "limit": 5})

    def test_fetch_screen_returns_empty_list_when_results_key_is_absent(self):
        out = signals.fetch_screen("http://x", "SP500", 5, poster=lambda *a, **k: {"notes": []})
        self.assertEqual(out, [])

    def test_fetch_screen_returns_empty_list_when_results_is_not_a_list(self):
        out = signals.fetch_screen(
            "http://x", "SP500", 5, poster=lambda *a, **k: {"results": "error: rate limited"}
        )
        self.assertEqual(out, [])

    def test_fetch_screen_skips_a_row_missing_symbol(self):
        payload = {
            "results": [
                {"rank": 1, "symbol": "AMZN"},
                {"rank": 2},  # malformed: no symbol
                {"rank": 3, "symbol": "AAPL"},
            ]
        }
        out = signals.fetch_screen("http://x", "SP500", 5, poster=lambda *a, **k: payload)
        self.assertEqual(out, ["AMZN", "AAPL"])


class TestFetchEntry(unittest.TestCase):
    def test_fetch_entry_posts_symbol_to_the_entry_endpoint(self):
        captured = {}

        def poster(url, payload, **k):
            captured["url"] = url
            captured["payload"] = payload
            return ENTRY_FIXTURE

        signals.fetch_entry("http://x", "AAPL", poster=poster)
        self.assertEqual(captured["url"], "http://x/entry")
        self.assertEqual(captured["payload"], {"symbol": "AAPL"})

    def test_fetch_entry_parses_prices_as_decimal(self):
        s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: ENTRY_FIXTURE)
        self.assertEqual(s.assessment, "buy_now")
        self.assertEqual(s.current_price, Decimal("347.10"))
        self.assertIsInstance(s.current_price, Decimal)
        self.assertEqual(s.invalidation_level, Decimal("257.85"))
        self.assertEqual(s.reason, "RSI 61")

    def test_fetch_entry_tolerates_null_price(self):
        # Review Focus #2
        payload = dict(ENTRY_FIXTURE, current_price=None)
        s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: payload)
        self.assertIsNone(s.current_price)

    def test_fetch_entry_tolerates_missing_price_key(self):
        # Key absent entirely, not just null -- a stricter form of Review Focus #2.
        payload = dict(ENTRY_FIXTURE)
        del payload["current_price"]
        del payload["invalidation_level"]
        s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: payload)
        self.assertIsNone(s.current_price)
        self.assertIsNone(s.invalidation_level)

    def test_fetch_entry_tolerates_missing_reason_key(self):
        payload = dict(ENTRY_FIXTURE)
        del payload["reason"]
        s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: payload)
        self.assertEqual(s.reason, "")

    def test_all_six_documented_assessments_are_known(self):
        self.assertEqual(
            signals.KNOWN_ASSESSMENTS,
            frozenset(
                {
                    "buy_now",
                    "wait_for_pullback",
                    "wait_for_breakout_confirmation",
                    "avoid",
                    "short_term_trade_only",
                    "long_term_investment_candidate",
                }
            ),
        )

    def test_unknown_assessment_is_preserved_not_coerced(self):
        # Review Focus #1 -- parsing keeps it; decide.py refuses to act on it
        payload = dict(ENTRY_FIXTURE, entry_assessment="teleport_now")
        s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: payload)
        self.assertEqual(s.assessment, "teleport_now")


if __name__ == "__main__":
    unittest.main()
