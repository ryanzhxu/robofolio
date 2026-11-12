import unittest
from decimal import Decimal

from runner import broker


class TestIsAuthenticated(unittest.TestCase):
    def test_is_authenticated_reads_the_flag(self):
        self.assertTrue(broker.is_authenticated("u", getter=lambda *a, **k: {"authenticated": True}))
        self.assertFalse(broker.is_authenticated("u", getter=lambda *a, **k: {"authenticated": False}))

    def test_is_authenticated_is_false_when_the_call_raises(self):
        def boom(*a, **k):
            raise OSError("refused")

        self.assertFalse(broker.is_authenticated("u", getter=boom))

    def test_is_authenticated_is_false_when_the_flag_key_is_absent(self):
        # Absence of the flag is not evidence of a live session.
        self.assertFalse(broker.is_authenticated("u", getter=lambda *a, **k: {"connected": True}))


class TestListAccounts(unittest.TestCase):
    def test_list_accounts_returns_the_accounts_list(self):
        out = broker.list_accounts("u", getter=lambda *a, **k: {"accounts": ["DUR304183"]})
        self.assertEqual(out, ["DUR304183"])

    def test_list_accounts_returns_empty_list_when_accounts_key_is_absent(self):
        out = broker.list_accounts("u", getter=lambda *a, **k: {"acctProps": {}})
        self.assertEqual(out, [])


class TestLivePositions(unittest.TestCase):
    def test_live_positions_maps_ticker_to_whole_share_quantity(self):
        rows = [{"ticker": "AAPL", "position": 10.0}, {"ticker": "MSFT", "position": 3.0}]
        out = broker.live_positions("u", "DUR304183", getter=lambda *a, **k: rows)
        self.assertEqual(out, {"AAPL": 10, "MSFT": 3})

    def test_live_positions_is_empty_when_the_account_holds_nothing(self):
        out = broker.live_positions("u", "DUR304183", getter=lambda *a, **k: [])
        self.assertEqual(out, {})

    def test_live_positions_skips_a_row_missing_a_ticker(self):
        rows = [{"position": 5.0}, {"ticker": "AAPL", "position": 10.0}]
        out = broker.live_positions("u", "DUR304183", getter=lambda *a, **k: rows)
        self.assertEqual(out, {"AAPL": 10})


class TestResolveConid(unittest.TestCase):
    def test_resolve_conid_takes_the_first_results_conid(self):
        out = broker.resolve_conid(
            "u", "AAPL", poster=lambda *a, **k: [{"conid": 265598}, {"conid": 999}]
        )
        self.assertEqual(out, 265598)

    def test_resolve_conid_posts_the_symbol_to_the_search_endpoint(self):
        captured = {}

        def poster(url, payload, **k):
            captured["url"] = url
            captured["payload"] = payload
            return [{"conid": 265598}]

        broker.resolve_conid("u", "AAPL", poster=poster)
        self.assertEqual(captured["url"], "u/iserver/secdef/search")
        self.assertEqual(captured["payload"], {"symbol": "AAPL"})

    def test_resolve_conid_is_none_when_no_results(self):
        self.assertIsNone(broker.resolve_conid("u", "ZZZZ", poster=lambda *a, **k: []))


class TestQuote(unittest.TestCase):
    def test_quote_returns_none_when_no_price_field_present(self):
        # observed live: snapshot can return only {"conid": ...}
        self.assertIsNone(broker.quote("u", 265598, getter=lambda *a, **k: [{"conid": 265598}]))

    def test_quote_parses_last_price_as_decimal(self):
        self.assertEqual(broker.quote("u", 265598, getter=lambda *a, **k: [{"31": "354.70"}]), Decimal("354.70"))

    def test_quote_re_requests_once_when_the_first_call_is_unprimed(self):
        calls = {"n": 0}

        def getter(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                return [{"conid": 265598}]
            return [{"31": "354.70"}]

        self.assertEqual(broker.quote("u", 265598, getter=getter), Decimal("354.70"))
        self.assertEqual(calls["n"], 2)


class TestPlaceLimitOrder(unittest.TestCase):
    def test_place_limit_order_sends_lmt_and_day(self):
        captured = {}

        def poster(url, payload, **k):
            captured.update(payload)
            return [{"order_id": "123", "order_status": "Submitted"}]

        broker.place_limit_order("u", "DUR304183", 265598, "BUY", 5, Decimal("350.00"), "ref-1", poster=poster)
        order = captured["orders"][0]
        self.assertEqual(order["orderType"], "LMT")
        self.assertEqual(order["tif"], "DAY")
        self.assertEqual(order["cOID"], "ref-1")

    def test_place_limit_order_posts_to_the_account_orders_endpoint(self):
        captured = {}

        def poster(url, payload, **k):
            captured["url"] = url
            return [{"order_id": "123", "order_status": "Submitted"}]

        broker.place_limit_order("u", "DUR304183", 265598, "BUY", 5, Decimal("350.00"), "ref-1", poster=poster)
        self.assertEqual(captured["url"], "u/iserver/account/DUR304183/orders")

    def test_place_limit_order_returns_the_order_id_and_status_on_success(self):
        r = broker.place_limit_order(
            "u",
            "DUR304183",
            265598,
            "BUY",
            5,
            Decimal("350.00"),
            "ref-1",
            poster=lambda *a, **k: [{"order_id": "123", "order_status": "Submitted"}],
        )
        self.assertTrue(r.submitted)
        self.assertEqual(r.order_id, "123")

    def test_place_limit_order_answers_a_confirmation_prompt(self):
        calls = []

        def poster(url, payload, **k):
            calls.append(url)
            if "reply" in url:
                return [{"order_id": "123", "order_status": "Submitted"}]
            return [{"id": "prompt-1", "message": ["warning 20: no market data"]}]

        r = broker.place_limit_order("u", "DUR304183", 265598, "BUY", 1, Decimal("1"), "ref-2", poster=poster)
        self.assertTrue(r.submitted)
        self.assertTrue(any("reply/prompt-1" in c for c in calls))

    def test_place_limit_order_reports_failure_when_prompt_never_resolves(self):
        def poster(url, payload, **k):
            return [{"id": "prompt-1", "message": ["again"]}]

        r = broker.place_limit_order("u", "DUR304183", 265598, "BUY", 1, Decimal("1"), "ref-3", poster=poster)
        self.assertFalse(r.submitted)

    def test_place_limit_order_stops_the_reply_chain_at_three_attempts(self):
        # The brief caps the confirmation chain at 3 replies; prove it doesn't
        # loop forever and doesn't send a 4th reply.
        reply_calls = []

        def poster(url, payload, **k):
            if "reply" in url:
                reply_calls.append(url)
            return [{"id": "prompt-1", "message": ["again"]}]

        broker.place_limit_order("u", "DUR304183", 265598, "BUY", 1, Decimal("1"), "ref-4", poster=poster)
        self.assertEqual(len(reply_calls), 3)

    def test_place_limit_order_chains_through_two_prompts(self):
        calls = []

        def poster(url, payload, **k):
            calls.append(url)
            if url == "u/iserver/reply/prompt-2":
                return [{"order_id": "999", "order_status": "Submitted"}]
            if url == "u/iserver/reply/prompt-1":
                return [{"id": "prompt-2", "message": ["second warning"]}]
            return [{"id": "prompt-1", "message": ["first warning"]}]

        r = broker.place_limit_order("u", "DUR304183", 265598, "BUY", 1, Decimal("1"), "ref-5", poster=poster)
        self.assertTrue(r.submitted)
        self.assertEqual(r.order_id, "999")


if __name__ == "__main__":
    unittest.main()


class TestPriceStatusPrefix(unittest.TestCase):
    """Field 31 arrives decorated: "C355.63" for a close, "H..." when halted.

    Observed live on DUR349510 outside trading hours. Before this,
    Decimal("C355.63") raised and the price was silently dropped, which
    looked identical to having no market-data entitlement.
    """

    def test_a_closing_price_prefix_is_stripped(self):
        self.assertEqual(
            broker.quote("u", 265598, getter=lambda *a, **k: [{"31": "C355.63"}]),
            Decimal("355.63"),
        )

    def test_a_halted_prefix_is_stripped(self):
        self.assertEqual(
            broker.quote("u", 265598, getter=lambda *a, **k: [{"31": "H42.50"}]),
            Decimal("42.50"),
        )

    def test_a_bare_number_still_parses(self):
        self.assertEqual(
            broker.quote("u", 265598, getter=lambda *a, **k: [{"31": "354.70"}]),
            Decimal("354.70"),
        )

    def test_a_genuinely_unparseable_value_is_none_not_an_exception(self):
        self.assertIsNone(broker.quote("u", 265598, getter=lambda *a, **k: [{"31": "n/a"}]))

    def test_an_empty_value_is_none(self):
        self.assertIsNone(broker.quote("u", 265598, getter=lambda *a, **k: [{"31": ""}]))

    def test_the_prefix_is_not_stripped_from_the_middle_of_a_number(self):
        # lstrip only removes leading characters; a stray C inside is unusable.
        self.assertIsNone(broker.quote("u", 265598, getter=lambda *a, **k: [{"31": "35C5.63"}]))
