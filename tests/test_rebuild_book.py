"""The recovery tool, focused on the two ways it can write stale data.

Both are silent, and both end with `reconciles: True` and exit 0 -- which
is the whole problem, because this is the designated recovery path for a
reconciliation halt and a human reads that line as "fixed".

1. **Mixed ref history.** Task 1 changed the ref to
   `{date}-{book}-{symbol}-{side}`. The live quant book has traded since
   2026-12-02 under the old `{date}-{symbol}-{side}`, so its trade list
   carries both. A parser that understands one format keeps the newest ref
   of that format and ignores every ref of the other, writing a stale
   entry price and a stale `opened_at`. `decide.held_days` is
   `(today - opened).days`, so a stale `opened_at` is instantly past
   `quant_hold_days` and the position is sold on the very next run.

2. **The whole account's trade list.** With two arms sharing an account,
   replaying every execution into one arm's cash and pricing its
   positions off the box-mate's fills attributes the box-mate's trading
   to this arm.
"""

import contextlib
import importlib.util
import io
import re
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from runner import store
from runner.broker import Fill, Trade
from runner.config import Config, load_config

_spec = importlib.util.spec_from_file_location(
    "rebuild_book", Path(__file__).resolve().parent.parent / "tools" / "rebuild_book.py"
)
rebuild_book = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rebuild_book)


def fill(quantity="10", price="100.00", commission="1.00") -> Fill:
    return Fill(Decimal(quantity), Decimal(price), Decimal(commission))


def trade(symbol: str, ref: str) -> Trade:
    return Trade(
        symbol=symbol, side="BUY", quantity=Decimal("10"), price=Decimal("100.00"),
        time="20261219-15:09:50", exchange="BATS", commission=Decimal("1.00"),
        order_ref=ref,
    )


class TestParseRef(unittest.TestCase):
    def test_the_old_format_still_parses(self):
        self.assertEqual(
            rebuild_book.parse_ref("2026-11-19-ACN-BUY", ""),
            ("2026-11-19", "ACN", "BUY"),
        )

    def test_the_arm_scoped_format_parses_and_drops_the_arm(self):
        self.assertEqual(
            rebuild_book.parse_ref("2026-12-19-quant-ACN-BUY", "quant"),
            ("2026-12-19", "ACN", "BUY"),
        )

    def test_a_hyphenated_symbol_survives_the_old_format(self):
        # BRK-B is why the parts are joined rather than indexed.
        self.assertEqual(
            rebuild_book.parse_ref("2026-11-19-BRK-B-BUY", ""),
            ("2026-11-19", "BRK-B", "BUY"),
        )

    def test_a_hyphenated_symbol_survives_the_arm_scoped_format(self):
        self.assertEqual(
            rebuild_book.parse_ref("2026-12-19-quant-BRK-B-BUY", "quant"),
            ("2026-12-19", "BRK-B", "BUY"),
        )

    def test_an_unnamed_arm_reads_an_arm_scoped_ref_as_a_bare_symbol(self):
        # Honest about the ambiguity: with no book configured there is
        # nothing to strip, so the symbol cross-check in `arm_executions`
        # is what rejects this, not the parser.
        self.assertEqual(
            rebuild_book.parse_ref("2026-12-19-quant-ACN-BUY", ""),
            ("2026-12-19", "quant-ACN", "BUY"),
        )

    def test_a_ref_too_short_to_carry_a_symbol_is_rejected(self):
        self.assertIsNone(rebuild_book.parse_ref("2026-11-19-BUY", ""))


class TestArmExecutions(unittest.TestCase):
    def test_a_box_mates_ref_is_dropped(self):
        """`value`'s fills must not be replayed into `quant`'s cash."""
        executions = {
            "2026-12-19-quant-ACN-BUY": fill(),
            "2026-12-19-value-ACN-BUY": fill(),
        }
        symbols = {ref: "ACN" for ref in executions}

        kept = rebuild_book.arm_executions(executions, symbols, "quant")

        self.assertEqual(list(kept), ["2026-12-19-quant-ACN-BUY"])

    def test_this_books_own_pre_cutover_refs_are_kept(self):
        """A mixed history is the live quant book's actual state."""
        executions = {
            "2026-12-02-ACN-BUY": fill(),
            "2026-12-19-quant-ACN-BUY": fill(),
        }
        symbols = {ref: "ACN" for ref in executions}

        kept = rebuild_book.arm_executions(executions, symbols, "quant")

        self.assertEqual(sorted(kept), sorted(executions))

    def test_a_hyphenated_symbol_is_kept_in_both_formats(self):
        executions = {
            "2026-12-02-BRK-B-BUY": fill(),
            "2026-12-19-quant-BRK-B-BUY": fill(),
        }
        symbols = {ref: "BRK-B" for ref in executions}

        kept = rebuild_book.arm_executions(executions, symbols, "quant")

        self.assertEqual(sorted(kept), sorted(executions))

    def test_nothing_is_dropped_on_a_single_arm_box(self):
        executions = {"2026-12-02-ACN-BUY": fill(), "2026-12-02-BRK-B-SELL": fill()}
        symbols = {"2026-12-02-ACN-BUY": "ACN", "2026-12-02-BRK-B-SELL": "BRK-B"}

        kept = rebuild_book.arm_executions(executions, symbols, "")

        self.assertEqual(sorted(kept), sorted(executions))

    def test_a_ref_the_broker_reports_a_different_symbol_for_is_dropped(self):
        # The only discriminator between a box-mate's ref and a bare
        # hyphenated symbol: no broker row ever reports `value-ACN`.
        executions = {"2026-12-19-value-ACN-BUY": fill()}

        kept = rebuild_book.arm_executions(executions, {"2026-12-19-value-ACN-BUY": "ACN"}, "")

        self.assertEqual(kept, {})


class TestEntryPrices(unittest.TestCase):
    def test_the_newest_buy_wins_across_a_mixed_history(self):
        """The bug this file exists for: the old-format BUY is older, and
        keeping it writes a December 2nd entry price and `opened_at` for a
        position opened on the 19th."""
        executions = {
            "2026-12-02-ACN-BUY": fill(price="90.00"),
            "2026-12-19-quant-ACN-BUY": fill(price="110.00"),
        }

        prices = rebuild_book.entry_prices(executions, "quant")

        self.assertEqual(prices["ACN"], (Decimal("110.00"), "2026-12-19T00:00:00"))

    def test_a_hyphenated_symbol_is_priced_under_its_real_name(self):
        executions = {"2026-12-19-quant-BRK-B-BUY": fill(price="410.00")}

        prices = rebuild_book.entry_prices(executions, "quant")

        self.assertEqual(prices["BRK-B"], (Decimal("410.00"), "2026-12-19T00:00:00"))

    def test_sells_are_not_priced_as_entries(self):
        executions = {"2026-12-19-quant-ACN-SELL": fill()}

        self.assertEqual(rebuild_book.entry_prices(executions, "quant"), {})


class TestReplayCash(unittest.TestCase):
    def test_both_ref_formats_are_replayed(self):
        executions = {
            "2026-12-02-ACN-BUY": fill(quantity="10", price="100.00"),
            "2026-12-19-quant-ACN-SELL": fill(quantity="10", price="110.00"),
        }

        cash, buys, sells = rebuild_book.replay_cash(Decimal("10000"), executions)

        self.assertEqual((buys, sells), (1, 1))
        self.assertEqual(cash, Decimal("10098"))  # -1001 +1099


class TestResolveUnknownSell(unittest.TestCase):
    def test_a_sell_of_unknown_quantity_resolves_to_the_whole_holding_when_gone(self):
        """SWKS: book held 63, broker holds none, so it fully sold."""
        self.assertEqual(rebuild_book.resolve_unknown_sell("SWKS", {"SWKS": 63}, {}), 63)

    def test_a_sell_of_unknown_quantity_resolves_to_zero_when_still_held(self):
        """AMAT: book held 15, broker still holds 15, so the sell never filled."""
        self.assertEqual(
            rebuild_book.resolve_unknown_sell("AMAT", {"AMAT": 15}, {"AMAT": 15}), 0
        )

    def test_a_partially_filled_unknown_sell_resolves_to_the_difference(self):
        self.assertEqual(
            rebuild_book.resolve_unknown_sell("PNR", {"PNR": 71}, {"PNR": 20}), 51
        )

    def test_a_peers_shares_must_be_subtracted_before_resolving(self):
        """Two arms holding the same symbol is routine, not an edge case.
        quant held SWKS 63 and sold all of it; a peer still holds 10, so
        the account now reports 10 -- which `arm_positions` strips out
        before this ever sees it."""
        account = {"SWKS": 10}
        peers = {"SWKS": 10}
        this_arms_share, _overclaimed = rebuild_book.arm_positions(account, peers)

        self.assertEqual(
            rebuild_book.resolve_unknown_sell("SWKS", {"SWKS": 63}, this_arms_share), 63
        )
        # Differencing against the raw account instead under-resolves it
        # by the peer's holding -- the bug this test pins shut.
        self.assertEqual(
            rebuild_book.resolve_unknown_sell("SWKS", {"SWKS": 63}, account), 53
        )

    def test_with_no_peers_the_arms_share_is_the_whole_account(self):
        """`peer_positions(())` is `{}`, so a single-arm box must resolve
        exactly as it did before peers were subtracted at all."""
        account = {"SWKS": 10}
        this_arms_share, _overclaimed = rebuild_book.arm_positions(account, {})

        self.assertEqual(
            rebuild_book.resolve_unknown_sell("SWKS", {"SWKS": 63}, this_arms_share),
            rebuild_book.resolve_unknown_sell("SWKS", {"SWKS": 63}, account),
        )


class TestStoreExecutions(unittest.TestCase):
    def conn_with_fills(self, rows: list[tuple]) -> sqlite3.Connection:
        """An in-memory `fills` table with one row per (symbol, side,
        quantity, fill_price, fill_source) tuple, each given a distinct
        ref so it can be keyed into `store_executions`'s returned dict."""
        conn = sqlite3.connect(":memory:")
        store.init_schema(conn)
        for i, (symbol, side, quantity, fill_price, fill_source) in enumerate(rows):
            store.log_fill(
                conn, "2026-12-19", symbol, side, f"2026-12-19-{symbol}-{side}-{i}",
                None, None, fill_price, fill_source, quantity, "1.00",
            )
        return conn

    def test_an_unfilled_unknown_sell_is_dropped_from_the_executions(self):
        """A zero-quantity sell must not reach replay_cash, which would credit
        nothing and leave the position unpriced."""
        execs, _ = rebuild_book.store_executions(
            self.conn_with_fills([("AMAT", "SELL", 0, "306.84", "broker")]),
            {"AMAT": 15}, {"AMAT": 15},
        )
        self.assertEqual(execs, {})

    def test_limit_fallback_rows_are_counted_and_still_replayed(self):
        execs, fallbacks = rebuild_book.store_executions(
            self.conn_with_fills([("SHAK", "BUY", 73, "67.57488", "limit_fallback")]),
            {}, {"SHAK": 73},
        )
        self.assertEqual(fallbacks, 1)
        self.assertEqual(len(execs), 1)

    def test_a_confirmed_zero_quantity_buy_is_dropped(self):
        """Unlike a SELL, a BUY has no `resolve_unknown_sell` to resolve it
        against -- `_confirmed_quantity`'s `settled = max(0, min(...))`
        branch can in principle confirm a broker execution of 0 shares,
        never observed on the live book, and it must still be dropped
        rather than replayed as a free fill. `entry_prices` then finds no
        price for the symbol and `main` refuses instead of guessing."""
        execs, _ = rebuild_book.store_executions(
            self.conn_with_fills([("MSFT", "BUY", 0, "410.00", "broker")]), {}, {},
        )
        self.assertEqual(execs, {})

    def test_no_broker_trades_and_no_local_fills_still_refuses(self):
        """Both sources empty must exit non-zero, as today."""
        execs, fallbacks = rebuild_book.store_executions(
            self.conn_with_fills([]), {}, {}
        )
        self.assertEqual((execs, fallbacks), ({}, 0))


class TestThisArmsShareOfTheAccount(unittest.TestCase):
    """The broker reports one quantity per symbol for the whole account."""

    def test_a_peers_shares_are_not_this_arms(self):
        self.assertEqual(
            rebuild_book.arm_positions({"ACN": 60}, {"ACN": 50}),
            ({"ACN": 10}, {}),
        )

    def test_a_symbol_held_entirely_by_a_peer_is_not_this_arms(self):
        self.assertEqual(
            rebuild_book.arm_positions({"ACN": 50}, {"ACN": 50}),
            ({}, {}),
        )

    def test_a_single_arm_box_keeps_the_account_verbatim(self):
        self.assertEqual(
            rebuild_book.arm_positions({"ACN": 10, "BRK-B": 2}, {}),
            ({"ACN": 10, "BRK-B": 2}, {}),
        )

    def test_a_peer_claiming_more_than_the_account_holds_is_reported(self):
        """Refusing is the point: the alternative is writing a negative
        position, and the peer book being wrong is itself the thing a
        human has to fix."""
        _share, overclaimed = rebuild_book.arm_positions({"ACN": 10}, {"ACN": 50})

        self.assertEqual(overclaimed, {"ACN": -40})


class TestInvalidationFor(unittest.TestCase):
    def test_the_quant_book_derives_its_stop_from_the_entry_price(self):
        cfg = load_config({"ROBOFOLIO_BOOK": "quant", "ROBOFOLIO_QUANT_STOP": "0.15"})
        self.assertEqual(
            rebuild_book.invalidation_for("quant", "AMAT", Decimal("328.87"), cfg),
            Decimal("328.87") * Decimal("0.85"),
        )

    def test_the_quant_book_never_calls_the_signals_service(self):
        """The service fails on ~29% of names; a price-derived stop cannot."""
        def explode(*_args, **_kwargs):
            raise AssertionError("the signals service must not be called for quant")
        cfg = load_config({"ROBOFOLIO_BOOK": "quant"})
        rebuild_book.invalidation_for(
            "quant", "AMAT", Decimal("328.87"), cfg, fetcher=explode
        )

    def test_the_signal_book_still_fetches_from_the_service(self):
        cfg = load_config({"ROBOFOLIO_BOOK": "signal"})
        level = rebuild_book.invalidation_for(
            "signal", "AAPL", Decimal("100"), cfg,
            fetcher=lambda base, symbol: Decimal("82.50"),
        )
        self.assertEqual(level, Decimal("82.50"))

    def test_the_empty_book_name_still_fetches_from_the_service(self):
        """A pre-arm-scoped box has `book == ""`, not `"signal"`."""
        cfg = load_config({})
        level = rebuild_book.invalidation_for(
            "", "AAPL", Decimal("100"), cfg,
            fetcher=lambda base, symbol: Decimal("82.50"),
        )
        self.assertEqual(level, Decimal("82.50"))

    def test_an_unknown_book_refuses_rather_than_guessing(self):
        cfg = load_config({"ROBOFOLIO_BOOK": "experiment"})
        with self.assertRaises(ValueError):
            rebuild_book.invalidation_for("experiment", "AAPL", Decimal("100"), cfg)


class TestMainWiring(unittest.TestCase):
    """main()'s own wiring, not the pure functions underneath.

    `test_a_peers_shares_must_be_subtracted_before_resolving` (above)
    pins `arm_positions` and `resolve_unknown_sell` composing correctly,
    but neither of those is where the bug was: it was in `main()`
    choosing which argument reaches `store_executions`. A test that only
    calls the helpers directly stays green even if `main()` goes back to
    passing the raw account, so this one drives `main()` itself, mocking
    only its collaborators that would otherwise touch the network or a
    real broker session.
    """

    def test_the_local_fallback_resolves_against_this_arms_share_not_the_account(self):
        # quant held SWKS 63 and sold all of it. A peer also holds SWKS,
        # so after the sale the account -- whole-account, per the broker
        # -- reports only the peer's 10. Differencing against the raw
        # account reads that as a partial sell (63-10=53); differencing
        # against this arm's share (10 minus the peer's 10 = 0) reads the
        # true full close (63-0=63) -- the distinction this test pins.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            conn = sqlite3.connect(db_path)
            store.init_schema(conn)
            conn.execute(
                "insert into positions(symbol,quantity,entry_price,invalidation_level,opened_at)"
                " values('SWKS', 63, '90.00', '80.00', '2026-11-01T00:00:00')"
            )
            conn.commit()
            store.log_fill(
                conn, "2026-12-19", "SWKS", "SELL", "2026-12-19-SWKS-SELL",
                None, None, "100.00", "broker", 0, "1.00",
            )
            conn.close()

            cfg = Config(
                account_id="DU000000",
                allocation_usd=Decimal("10000"),
                per_position_usd=Decimal("2000"),
                max_positions=5,
                drawdown_limit=Decimal("0.10"),
                gateway_base="https://localhost:5000/v1/api",
                signals_base="https://signals.invalid",
                db_path=db_path,
                dry_run=True,
                limit_slippage=Decimal("0.002"),
                entry_support_band=Decimal("0.025"),
                min_share_price=Decimal("20"),
                take_profit=Decimal("0.05"),
                max_hold_days=90,
                healthcheck_url=None,
                finnhub_key=None,
                book="",
                peer_db_paths=("/tmp/ignored-peer.db",),
            )

            output = io.StringIO()
            with patch.object(rebuild_book, "load_config", return_value=cfg), \
                 patch.object(rebuild_book.broker, "live_positions", return_value={"SWKS": 10}), \
                 patch.object(rebuild_book.broker, "trades", return_value=[]), \
                 patch.object(rebuild_book.store, "peer_positions", return_value={"SWKS": 10}), \
                 patch("sys.argv", ["rebuild_book.py"]), \
                 contextlib.redirect_stdout(output):
                exit_code = rebuild_book.main()

        self.assertEqual(exit_code, 0)  # dry run; nothing written
        printed = output.getvalue()
        match = re.search(r"cash\s+\S+\s*->\s*([0-9.]+)", printed)
        self.assertIsNotNone(match, printed)
        self.assertEqual(Decimal(match.group(1)), Decimal("16299.00"))


if __name__ == "__main__":
    unittest.main()
