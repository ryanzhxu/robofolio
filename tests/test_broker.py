import unittest
from decimal import Decimal

from runner import broker

# A cold snapshot subscription waits between attempts in production;
# zero it here so the suite stays instant. The wait itself is covered by
# TestSnapshotPriming below, which injects its own sleeper and asserts on it.
PRODUCTION_PRIME_WAIT = broker._SNAPSHOT_PRIME_WAIT_SECONDS
broker._SNAPSHOT_PRIME_WAIT_SECONDS = 0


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


def hit(conid, exchange, company, types=("STK",)):
    """A `secdef/search` hit, shaped as the live gateway returns them.

    Note what is absent: there is no currency field. That is why
    resolution needs the second `trsrv/secdef` call.
    """
    return {
        "conid": conid,
        "description": exchange,
        "companyName": company,
        "symbol": "X",
        "sections": [{"secType": t} for t in types],
    }


# IBKR appends this to every response.
SENTINEL = {"conid": 2147483647, "description": None, "companyName": None,
            "symbol": None, "sections": [{"secType": "BOND"}]}


def secdef(*rows):
    """A `trsrv/secdef` reply: (conid, currency, listingExchange) triples."""
    return {
        "secdef": [
            {"conid": conid, "currency": currency, "listingExchange": venue,
             "assetClass": "STK", "ticker": "X"}
            for conid, currency, venue in rows
        ]
    }


def gateway(search_body, secdef_body):
    """A (poster, getter) pair standing in for the two gateway calls."""
    return (lambda *a, **k: search_body), (lambda *a, **k: secdef_body)


class TestResolveConid(unittest.TestCase):
    """The contract must be identified by what it *is*, not by position.

    Taking the first hit put the live order path one step from buying the
    wrong instrument. Measured on the gateway 2026-12-01: 33 of the 435
    universe symbols had a non-stock first hit, every one a mega-cap
    whose ticker collides with a futures root -- MCD -> EMicro CAD USD,
    PEP -> 1k Pepe Perp futures, T -> Wheat, CL -> Crude Oil, C -> Cocoa.
    It had already fired once: `ZS` resolved to Soybean Futures on
    2026-11-16 and the order was rejected, logged as "unexpected response
    from order endpoint".

    Hit order is not stable either -- `MCD` returned the CME contract
    first in one audit and NYSE McDonald's an hour later for the same
    request -- so position carries no information at all.
    """

    def test_a_futures_contract_is_skipped_for_the_stock(self):
        poster, getter = gateway(
            [hit(689665949, "CME", "Micro E-mini S&P MidCap 400 Futures",
                 ("IND", "FUT", "BAG")),
             hit(9408, "NYSE", "MARSH & MCLENNAN COS"),
             SENTINEL],
            secdef((9408, "USD", "NYSE")),
        )
        self.assertEqual(broker.resolve_conid("u", "MMC", poster=poster, getter=getter), 9408)

    def test_a_foreign_listing_is_skipped_for_the_usd_one(self):
        # WBD as measured: the Mexican listing came back first.
        poster, getter = gateway(
            [hit(555915906, "MEXI", "WARNER BROS DISCOVERY INC"),
             hit(554208351, "VALUE", "WARNER BROS DISCOVERY INC"),
             SENTINEL],
            secdef((555915906, "MXN", "MEXI"), (554208351, "USD", "VALUE")),
        )
        self.assertEqual(
            broker.resolve_conid("u", "WBD", poster=poster, getter=getter), 554208351
        )

    def test_currency_decides_not_the_exchange_code(self):
        # The case that killed the exchange-allowlist approach. MMC's
        # only VALUE-listed stock is a GBP-denominated UK company called
        # MANAGEMENT CONSULTING GROUP -- a different business entirely.
        # VALUE is also where the *US* listings of AES, DFS, K, X and WBD
        # appear, so the code cannot be read as foreign either. Only the
        # currency separates them.
        poster, getter = gateway(
            [hit(37102603, "VALUE", "MANAGEMENT CONSULTING GROUP"), SENTINEL],
            secdef((37102603, "GBP", "VALUE")),
        )
        self.assertIsNone(broker.resolve_conid("u", "MMC", poster=poster, getter=getter))

    def test_a_usd_listing_on_the_value_venue_still_resolves(self):
        # The other half of the same lesson: AES's US listing really is
        # on VALUE, so rejecting the venue outright would drop it.
        poster, getter = gateway(
            [hit(348125827, "MEXI", "AES CORP"),
             hit(2560358, "VALUE", "AES CORP"),
             hit(13013267, "SWB", "AES CORP"),
             SENTINEL],
            secdef((348125827, "MXN", "MEXI"), (2560358, "USD", "VALUE"),
                   (13013267, "EUR", "SWB")),
        )
        self.assertEqual(
            broker.resolve_conid("u", "AES", poster=poster, getter=getter), 2560358
        )

    def test_no_usd_stock_resolves_to_none_rather_than_a_guess(self):
        poster, getter = gateway(
            [hit(458402008, "MEXI", "MARSH & MCLENNAN COS"),
             hit(430245882, "WSE", "MM CONFERENCES SA"),
             SENTINEL],
            secdef((458402008, "MXN", "MEXI"), (430245882, "PLN", "WSE")),
        )
        self.assertIsNone(broker.resolve_conid("u", "MMC", poster=poster, getter=getter))

    def test_a_non_stock_asset_class_is_rejected_even_if_usd(self):
        poster, getter = gateway(
            [hit(81829068, "CME", "EMicro CAD USD"), SENTINEL],
            {"secdef": [{"conid": 81829068, "currency": "USD",
                         "listingExchange": "CME", "assetClass": "FUT"}]},
        )
        self.assertIsNone(broker.resolve_conid("u", "MCD", poster=poster, getter=getter))

    def test_the_sentinel_bond_hit_is_never_selected(self):
        poster, getter = gateway([SENTINEL], secdef())
        self.assertIsNone(broker.resolve_conid("u", "ZZZZ", poster=poster, getter=getter))

    def test_a_clean_us_listing_still_resolves(self):
        poster, getter = gateway(
            [hit(265598, "NASDAQ", "APPLE INC", ("STK", "OPT", "WAR")),
             hit(532640894, "TSE", "APPLE INC-CDR"), SENTINEL],
            secdef((265598, "USD", "NASDAQ"), (532640894, "CAD", "TSE")),
        )
        self.assertEqual(
            broker.resolve_conid("u", "AAPL", poster=poster, getter=getter), 265598
        )

    def test_a_hit_with_no_sections_is_not_trusted(self):
        # An order path must not accept a contract it cannot identify.
        poster, getter = gateway([{"conid": 265598}], secdef((265598, "USD", "NASDAQ")))
        self.assertIsNone(broker.resolve_conid("u", "AAPL", poster=poster, getter=getter))

    def test_the_candidate_conids_are_batched_into_one_secdef_call(self):
        # Two requests per symbol however many listings the ticker has.
        calls = []

        def getter(url, **k):
            calls.append(url)
            return secdef((265598, "USD", "NASDAQ"), (532640894, "CAD", "TSE"))

        broker.resolve_conid(
            "u", "AAPL",
            poster=lambda *a, **k: [hit(265598, "NASDAQ", "APPLE INC"),
                                    hit(532640894, "TSE", "APPLE INC-CDR")],
            getter=getter,
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("265598,532640894", calls[0])

    def test_resolve_conid_posts_the_symbol_to_the_search_endpoint(self):
        captured = {}

        def poster(url, payload, **k):
            captured["url"] = url
            captured["payload"] = payload
            return [hit(265598, "NASDAQ", "APPLE INC")]

        broker.resolve_conid(
            "u", "AAPL", poster=poster,
            getter=lambda *a, **k: secdef((265598, "USD", "NASDAQ")),
        )
        self.assertEqual(captured["url"], "u/iserver/secdef/search")
        self.assertEqual(captured["payload"], {"symbol": "AAPL"})

    def test_resolve_conid_is_none_when_no_results(self):
        poster, getter = gateway([], secdef())
        self.assertIsNone(broker.resolve_conid("u", "ZZZZ", poster=poster, getter=getter))

    def test_the_share_class_fallback_still_runs(self):
        def poster(url, payload, **k):
            if payload["symbol"] == "BRK B":
                return [hit(72063691, "NYSE", "BERKSHIRE HATHAWAY INC-CL B")]
            return []

        self.assertEqual(
            broker.resolve_conid(
                "u", "BRK-B", poster=poster,
                getter=lambda *a, **k: secdef((72063691, "USD", "NYSE")),
            ),
            72063691,
        )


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


class TestSnapshotPriming(unittest.TestCase):
    """A cold contract's first snapshot call subscribes and returns no price.

    Measured on the box against two cold contracts: a back-to-back retry
    returned None for both, while the same call three seconds later returned
    60.62 and 101.50. Every contract is cold at the start of a daily run, so
    an immediate retry made all 20 symbols fall back to the signals feed's
    last close while real-time quotes were available.
    """

    UNPRIMED = [{"conid": 265598}]
    PRIMED = [{"conid": 265598, "31": "356.23"}]

    def test_a_price_arriving_on_the_second_attempt_is_returned(self):
        bodies = [self.UNPRIMED, self.PRIMED]
        price = broker.quote(
            "u", 265598, getter=lambda *a, **k: bodies.pop(0), sleeper=lambda _: None
        )
        self.assertEqual(price, Decimal("356.23"))

    def test_a_price_arriving_only_on_the_third_attempt_is_returned(self):
        bodies = [self.UNPRIMED, self.UNPRIMED, self.PRIMED]
        price = broker.quote(
            "u", 265598, getter=lambda *a, **k: bodies.pop(0), sleeper=lambda _: None
        )
        self.assertEqual(price, Decimal("356.23"))

    def test_it_waits_between_attempts_rather_than_retrying_immediately(self):
        waits = []
        broker.quote(
            "u", 265598, getter=lambda *a, **k: self.UNPRIMED, sleeper=waits.append
        )
        # Three attempts means two waits.
        self.assertEqual(len(waits), 2)

    def test_the_production_wait_is_a_real_pause(self):
        # This module zeroes the wait so the suite stays instant; the value
        # that actually ships must not be zero, or the retry is immediate
        # again and every symbol falls back to the last close.
        self.assertGreater(PRODUCTION_PRIME_WAIT, 0)

    def test_it_does_not_wait_after_the_final_attempt(self):
        waits = []
        bodies = [self.UNPRIMED, self.PRIMED]
        broker.quote(
            "u", 265598, getter=lambda *a, **k: bodies.pop(0), sleeper=waits.append
        )
        self.assertEqual(len(waits), 1)

    def test_a_permanently_unprimed_contract_still_gives_up(self):
        calls = []

        def getter(*a, **k):
            calls.append(1)
            return self.UNPRIMED

        self.assertIsNone(broker.quote("u", 265598, getter=getter, sleeper=lambda _: None))
        self.assertEqual(len(calls), 3)


class TestShareClassSymbols(unittest.TestCase):
    """IBKR spells a share class with a space: "BRK B", not "BRK-B".

    Measured against the live gateway: "BRK-B" and "BRK.B" both return
    {"error": "No symbol found"}; "BRK B" returns conid 72063691. BRK-B is in
    the configured universe, so without the rewrite the runner silently
    skipped it -- failing closed, but skipping a name it should consider.
    """

    def test_a_hyphenated_class_becomes_a_space(self):
        self.assertEqual(broker.ibkr_symbol("BRK-B"), "BRK B")

    def test_a_dotted_class_becomes_a_space(self):
        self.assertEqual(broker.ibkr_symbol("BRK.B"), "BRK B")

    def test_a_plain_symbol_is_untouched(self):
        self.assertEqual(broker.ibkr_symbol("AAPL"), "AAPL")

    def test_the_symbol_as_given_is_tried_first(self):
        tried = []

        def poster(url, payload, **k):
            tried.append(payload["symbol"])
            return [hit(265598, "NASDAQ", "APPLE INC")]

        self.assertEqual(
            broker.resolve_conid(
                "u", "AAPL", poster=poster,
                getter=lambda *a, **k: secdef((265598, "USD", "NASDAQ")),
            ),
            265598,
        )
        self.assertEqual(tried, ["AAPL"])

    def test_it_falls_back_to_the_ibkr_spelling(self):
        tried = []

        def poster(url, payload, **k):
            tried.append(payload["symbol"])
            if payload["symbol"] == "BRK B":
                return [hit(72063691, "NYSE", "BERKSHIRE HATHAWAY INC-CL B")]
            return {"error": "No symbol found"}

        self.assertEqual(
            broker.resolve_conid(
                "u", "BRK-B", poster=poster,
                getter=lambda *a, **k: secdef((72063691, "USD", "NYSE")),
            ),
            72063691,
        )
        self.assertEqual(tried, ["BRK-B", "BRK B"])

    def test_a_plain_symbol_is_not_searched_twice(self):
        tried = []

        def poster(url, payload, **k):
            tried.append(payload["symbol"])
            return {"error": "No symbol found"}

        self.assertIsNone(broker.resolve_conid("u", "AAPL", poster=poster))
        self.assertEqual(tried, ["AAPL"])

    def test_an_unknown_symbol_still_returns_none(self):
        self.assertIsNone(
            broker.resolve_conid(
                "u", "NOPE-X", poster=lambda *a, **k: {"error": "No symbol found"}
            )
        )


class TestWirePrice(unittest.TestCase):
    """The gateway wants a cent-quantized JSON *number*, not a string.

    Measured against the live gateway with /orders/whatif:
        price as NUMBER 1.00   -> 200
        price as STRING "1.00" -> 400
    The payload used to send str(limit_price), so every live order would have
    been rejected with an opaque 400. The suite never caught it because its
    transports are injected.
    """

    def test_the_price_is_a_number_not_a_string(self):
        self.assertIsInstance(broker.wire_price(Decimal("355.63")), float)

    def test_a_float_artefact_is_quantized_to_the_cent(self):
        # What the signals feed actually produces.
        self.assertEqual(broker.wire_price(Decimal("1092.2099609375")), 1092.21)

    def test_a_clean_two_decimal_price_is_unchanged(self):
        self.assertEqual(broker.wire_price(Decimal("97.91")), 97.91)

    def test_a_half_cent_rounds_up(self):
        self.assertEqual(broker.wire_price(Decimal("10.005")), 10.01)

    def test_a_whole_number_keeps_its_value(self):
        self.assertEqual(broker.wire_price(Decimal("526")), 526.0)

    def test_the_order_payload_carries_a_numeric_price(self):
        captured = {}

        def poster(url, payload, **k):
            captured.update(payload)
            return [{"order_id": "1", "order_status": "Submitted"}]

        broker.place_limit_order(
            "u", "DUR304183", 265598, "BUY", 1,
            Decimal("1092.2099609375"), "ref", poster=poster,
        )
        price = captured["orders"][0]["price"]
        self.assertIsInstance(price, float)
        self.assertEqual(price, 1092.21)
        self.assertNotIsInstance(price, str)


# One real row, trimmed to the fields this reads. Shape taken from the live
# gateway: every numeric arrives as a *string*, and `side` is one letter.
FILL_ROW = {
    "execution_id": "0000e0d5.6918a1b2.01.01",
    "symbol": "AAPL",
    "side": "B",
    "trade_time": "20261116-15:30:12",
    "trade_time_r": 1794825012000,
    "size": "1",
    "price": "355.40",
    "exchange": "IEX",
    "commission": "0.01",
    "net_amount": 355.40,
    "account": "DUR304183",
    "order_ref": "robofolio-2026-11-16-AAPL",
    "conid": "265598",
}


class TestTrades(unittest.TestCase):
    def test_a_lookback_is_sent_only_when_asked_for(self):
        # Without `days` the gateway decides, and what it returns is not
        # enough to find a fill that landed after an earlier session.
        urls = []
        for days in (None, 7):
            broker.trades("u", "DUR304183", days=days, getter=lambda url, **k: urls.append(url))
        self.assertEqual(
            urls, ["u/iserver/account/trades", "u/iserver/account/trades?days=7"])

    def test_a_fill_row_is_parsed(self):
        [trade] = broker.trades("u", "DUR304183", getter=lambda *a, **k: [FILL_ROW])
        self.assertEqual(trade.symbol, "AAPL")
        self.assertEqual(trade.side, "BUY")
        self.assertEqual(trade.quantity, Decimal("1"))
        self.assertEqual(trade.price, Decimal("355.40"))
        self.assertEqual(trade.time, "20261116-15:30:12")
        self.assertEqual(trade.commission, Decimal("0.01"))
        self.assertEqual(trade.order_ref, "robofolio-2026-11-16-AAPL")

    def test_a_sell_side_letter_becomes_sell(self):
        row = FILL_ROW | {"side": "S"}
        [trade] = broker.trades("u", "DUR304183", getter=lambda *a, **k: [row])
        self.assertEqual(trade.side, "SELL")

    def test_an_unrecognised_side_is_kept_verbatim(self):
        # Reported, not guessed at -- the digest should show whatever the
        # broker said rather than silently calling it a buy.
        row = FILL_ROW | {"side": "X"}
        [trade] = broker.trades("u", "DUR304183", getter=lambda *a, **k: [row])
        self.assertEqual(trade.side, "X")

    def test_rows_for_another_account_are_excluded(self):
        other = FILL_ROW | {"account": "DUR349510", "symbol": "NVDA"}
        rows = [FILL_ROW, other]
        trades = broker.trades("u", "DUR304183", getter=lambda *a, **k: rows)
        self.assertEqual([t.symbol for t in trades], ["AAPL"])

    def test_a_row_with_no_account_field_is_kept(self):
        # Only an explicit *different* account excludes a row. A missing
        # field must not hide a fill that did happen.
        row = {k: v for k, v in FILL_ROW.items() if k != "account"}
        trades = broker.trades("u", "DUR304183", getter=lambda *a, **k: [row])
        self.assertEqual(len(trades), 1)

    def test_a_malformed_row_is_skipped_not_fatal(self):
        rows = ["nonsense", {"symbol": "KO"}, FILL_ROW]
        trades = broker.trades("u", "DUR304183", getter=lambda *a, **k: rows)
        self.assertEqual([t.symbol for t in trades], ["KO", "AAPL"])

    def test_an_unparseable_number_becomes_none_rather_than_raising(self):
        row = FILL_ROW | {"price": "", "size": "n/a", "commission": None}
        [trade] = broker.trades("u", "DUR304183", getter=lambda *a, **k: [row])
        self.assertIsNone(trade.price)
        self.assertIsNone(trade.quantity)
        self.assertIsNone(trade.commission)

    def test_a_non_list_body_yields_no_trades(self):
        self.assertEqual(broker.trades("u", "DUR304183", getter=lambda *a, **k: {}), [])

    def test_the_account_is_not_in_the_url(self):
        # The endpoint is account-less and returns every account the session
        # can see; filtering is this function's job. Putting the id in the
        # path would 404.
        seen = []

        def getter(url, *a, **k):
            seen.append(url)
            return []

        broker.trades("https://localhost:5000/v1/api", "DUR304183", getter=getter)
        self.assertEqual(seen, ["https://localhost:5000/v1/api/iserver/account/trades"])


# The real shape, captured from the live gateway on 2026-11-16 while the
# account held four positions. Note: no "ticker" key anywhere.
LIVE_POSITION_ROW = {
    "acctId": "DUR304183",
    "conid": 5552,
    "contractDesc": "CDNS",
    "position": 6.0,
    "mktPrice": 309.4881592,
    "mktValue": 1856.93,
    "currency": "USD",
    "avgCost": 310.78666965,
    "unrealizedPnl": -7.79,
    "assetClass": "STK",
}


class TestLivePositionsFieldNames(unittest.TestCase):
    def test_the_symbol_comes_from_contract_desc(self):
        # The field names had never been verified: the endpoint returns []
        # when flat, so every earlier check proved nothing. Reading the
        # wrong key returned {} on the first day the account ever held
        # stock, which reads as "the account is flat" and halts the next
        # run on a reconciliation mismatch.
        out = broker.live_positions("u", "DUR304183", getter=lambda *a, **k: [LIVE_POSITION_ROW])
        self.assertEqual(out, {"CDNS": 6})

    def test_an_explicit_ticker_still_wins(self):
        row = LIVE_POSITION_ROW | {"ticker": "OVERRIDE"}
        out = broker.live_positions("u", "DUR304183", getter=lambda *a, **k: [row])
        self.assertEqual(out, {"OVERRIDE": 6})

    def test_a_row_with_neither_name_is_skipped(self):
        row = {k: v for k, v in LIVE_POSITION_ROW.items() if k != "contractDesc"}
        out = broker.live_positions("u", "DUR304183", getter=lambda *a, **k: [row, LIVE_POSITION_ROW])
        self.assertEqual(out, {"CDNS": 6})

    def test_the_four_positions_from_the_first_live_day_all_parse(self):
        rows = [
            LIVE_POSITION_ROW,
            LIVE_POSITION_ROW | {"contractDesc": "CSCO", "position": 20.0},
            LIVE_POSITION_ROW | {"contractDesc": "NOW", "position": 20.0},
            LIVE_POSITION_ROW | {"contractDesc": "PANW", "position": 6.0},
        ]
        out = broker.live_positions("u", "DUR304183", getter=lambda *a, **k: rows)
        self.assertEqual(out, {"CDNS": 6, "CSCO": 20, "NOW": 20, "PANW": 6})


class TestUnexpectedOrderResponsesAreQuotedBack(unittest.TestCase):
    """An error message that omits the evidence cannot be diagnosed later.

    This cost a real order. On the first day the strategy traded, four
    orders filled and a fifth failed with a bare "unexpected response from
    order endpoint" -- which says only that the gateway did not send what
    was expected, and nothing about what it did send. The run log is the
    only record an unattended process leaves.
    """

    def test_a_non_list_response_is_quoted(self):
        r = broker.place_limit_order(
            "u", "DUR304183", 1, "BUY", 1, Decimal("1"), "ref",
            poster=lambda *a, **k: {"error": "Order value exceeds limit"},
        )
        self.assertFalse(r.submitted)
        self.assertIn("Order value exceeds limit", r.message)

    def test_an_empty_list_response_is_quoted(self):
        r = broker.place_limit_order(
            "u", "DUR304183", 1, "BUY", 1, Decimal("1"), "ref", poster=lambda *a, **k: [],
        )
        self.assertFalse(r.submitted)
        self.assertIn("[]", r.message)

    def test_a_non_dict_row_is_quoted(self):
        r = broker.place_limit_order(
            "u", "DUR304183", 1, "BUY", 1, Decimal("1"), "ref",
            poster=lambda *a, **k: ["rejected: no market data permissions"],
        )
        self.assertFalse(r.submitted)
        self.assertIn("no market data permissions", r.message)

    def test_a_missing_order_id_quotes_the_row(self):
        r = broker.place_limit_order(
            "u", "DUR304183", 1, "BUY", 1, Decimal("1"), "ref",
            poster=lambda *a, **k: [{"error": "insufficient buying power"}],
        )
        self.assertFalse(r.submitted)
        self.assertIn("insufficient buying power", r.message)

    def test_an_unresolved_prompt_chain_quotes_the_last_response(self):
        r = broker.place_limit_order(
            "u", "DUR304183", 1, "BUY", 1, Decimal("1"), "ref",
            poster=lambda *a, **k: [{"id": "p1", "message": ["are you sure"]}],
        )
        self.assertFalse(r.submitted)
        self.assertIn("are you sure", r.message)

    def test_a_long_response_is_truncated_to_one_log_line(self):
        r = broker.place_limit_order(
            "u", "DUR304183", 1, "BUY", 1, Decimal("1"), "ref",
            poster=lambda *a, **k: {"detail": "x" * 5000},
        )
        self.assertLess(len(r.message), 500)
        self.assertIn("...", r.message)

    def test_a_successful_order_message_is_unchanged(self):
        r = broker.place_limit_order(
            "u", "DUR304183", 1, "BUY", 1, Decimal("1"), "ref",
            poster=lambda *a, **k: [{"order_id": "123", "order_status": "Submitted"}],
        )
        self.assertTrue(r.submitted)
        self.assertEqual(r.message, "Submitted")


def ex(ref="r1", symbol="CDNS", qty="6", price="310.62", comm="1.00", side="BUY"):
    return broker.Trade(
        symbol=symbol, side=side,
        quantity=None if qty is None else Decimal(qty),
        price=None if price is None else Decimal(price),
        time="20261116-15:05:37", exchange="BATS",
        commission=None if comm is None else Decimal(comm),
        order_ref=ref,
    )


class TestFillsByRef(unittest.TestCase):
    def test_a_single_execution_is_reported_as_itself(self):
        f = broker.fills_by_ref([ex()])["r1"]
        self.assertEqual((f.quantity, f.price, f.commission),
                         (Decimal("6"), Decimal("310.62"), Decimal("1.00")))

    def test_partial_executions_are_summed_and_price_weighted(self):
        # A split fill must be recorded at what was really paid across the
        # pieces, not at whichever row arrived last.
        f = broker.fills_by_ref([
            ex(qty="4", price="310.00", comm="0.60"),
            ex(qty="2", price="311.86", comm="0.40"),
        ])["r1"]
        self.assertEqual(f.quantity, Decimal("6"))
        self.assertEqual(f.price, Decimal("310.62"))   # (4*310 + 2*311.86)/6
        self.assertEqual(f.commission, Decimal("1.00"))

    def test_separate_refs_stay_separate(self):
        out = broker.fills_by_ref([ex(ref="a"), ex(ref="b", symbol="CSCO", price="95.29")])
        self.assertEqual(sorted(out), ["a", "b"])
        self.assertEqual(out["b"].price, Decimal("95.29"))

    def test_an_execution_with_no_ref_is_skipped(self):
        # A manual or external order cannot be attributed to a decision.
        self.assertEqual(broker.fills_by_ref([ex(ref="")]), {})

    def test_an_execution_missing_a_price_is_skipped(self):
        # It cannot contribute to a weighted average, and guessing would
        # defeat the point of asking the broker.
        self.assertEqual(broker.fills_by_ref([ex(price=None)]), {})

    def test_an_execution_missing_a_quantity_is_skipped(self):
        self.assertEqual(broker.fills_by_ref([ex(qty=None)]), {})

    def test_a_nonpositive_quantity_is_skipped_rather_than_dividing_by_zero(self):
        self.assertEqual(broker.fills_by_ref([ex(qty="0")]), {})

    def test_a_missing_commission_counts_as_zero_not_as_a_failure(self):
        f = broker.fills_by_ref([ex(comm=None)])["r1"]
        self.assertEqual(f.commission, Decimal("0"))

    def test_the_first_live_days_four_fills(self):
        # Captured from the account on 2026-11-16.
        rows = [
            ex(ref="2026-11-16-CDNS-BUY", symbol="CDNS", qty="6", price="310.62"),
            ex(ref="2026-11-16-NOW-BUY", symbol="NOW", qty="20", price="99.59"),
            ex(ref="2026-11-16-CSCO-BUY", symbol="CSCO", qty="20", price="95.29"),
            ex(ref="2026-11-16-PANW-BUY", symbol="PANW", qty="6", price="315.37"),
        ]
        out = broker.fills_by_ref(rows)
        self.assertEqual(len(out), 4)
        self.assertEqual(out["2026-11-16-CDNS-BUY"].price, Decimal("310.62"))
        self.assertEqual(sum(f.commission for f in out.values()), Decimal("4.00"))
