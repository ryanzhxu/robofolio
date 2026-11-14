"""Finnhub is the only price source measured to be live during trading.

Mid-session on 2026-11-13 the signal box's IBKR snapshot returned no price
fields at all and the quant box's was flagged delayed, while Finnhub was
0.1-0.6 minutes old with prices moving. These pin the parsing, and
especially the cases where a bad value must become None rather than a
price the strategy would size against.
"""

import unittest
from decimal import Decimal

from runner import finnhub

KEY = "test-key"


def body(payload):
    return lambda *a, **k: payload


class TestQuote(unittest.TestCase):
    def test_the_current_price_is_returned_as_decimal(self):
        price = finnhub.quote("AAPL", KEY, getter=body({"c": 357.69, "pc": 355.0}))
        self.assertEqual(price, Decimal("357.69"))
        self.assertIsInstance(price, Decimal)

    def test_the_price_goes_through_str_so_no_float_artefact_survives(self):
        # Decimal(float) would carry the binary artefact into the money path.
        price = finnhub.quote("X", KEY, getter=body({"c": 0.1}))
        self.assertEqual(price, Decimal("0.1"))

    def test_a_zero_price_is_treated_as_absent(self):
        # Finnhub returns 0 for a symbol it has nothing for. Sizing against
        # zero would divide by zero before it could do anything worse.
        self.assertIsNone(finnhub.quote("NOPE", KEY, getter=body({"c": 0})))

    def test_a_negative_price_is_treated_as_absent(self):
        self.assertIsNone(finnhub.quote("X", KEY, getter=body({"c": -5})))

    def test_a_missing_current_field_is_none(self):
        self.assertIsNone(finnhub.quote("X", KEY, getter=body({"pc": 100})))

    def test_a_null_current_field_is_none(self):
        self.assertIsNone(finnhub.quote("X", KEY, getter=body({"c": None})))

    def test_an_unparseable_price_is_none_rather_than_raising(self):
        self.assertIsNone(finnhub.quote("X", KEY, getter=body({"c": "n/a"})))

    def test_a_non_dict_body_is_none(self):
        self.assertIsNone(finnhub.quote("X", KEY, getter=body([1, 2, 3])))

    def test_no_api_key_means_no_call_and_no_price(self):
        def exploding(*a, **k):
            raise AssertionError("must not call Finnhub without a key")

        self.assertIsNone(finnhub.quote("AAPL", "", getter=exploding))

    def test_the_symbol_and_token_are_in_the_url(self):
        seen = {}

        def getter(url, *a, **k):
            seen["url"] = url
            return {"c": 1.0}

        finnhub.quote("MSFT", KEY, getter=getter)
        self.assertIn("symbol=MSFT", seen["url"])
        self.assertIn(f"token={KEY}", seen["url"])

    def test_the_screener_spelling_is_passed_through_unchanged(self):
        # Measured live: both BRK-B and BRK.B resolve at Finnhub, so there
        # is no reason to rewrite what the screener emits.
        seen = {}

        def getter(url, *a, **k):
            seen["url"] = url
            return {"c": 589.83}

        finnhub.quote("BRK-B", KEY, getter=getter)
        self.assertIn("symbol=BRK-B", seen["url"])


if __name__ == "__main__":
    unittest.main()
