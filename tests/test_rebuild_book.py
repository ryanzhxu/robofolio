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

3. **One execution source instead of both.** The broker's trade list does
   not reach back far; the book's own `fills` table is the only
   complete history. Preferring either one replays a history with a hole
   in it -- measured on the live quant book, preferring the broker
   replayed 19 buys of 40 and proposed cash wrong by about the whole
   allocation.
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

from runner import quant, store
from runner.broker import Fill, Trade
from runner.config import Config, load_config

_spec = importlib.util.spec_from_file_location(
    "rebuild_book", Path(__file__).resolve().parent.parent / "tools" / "rebuild_book.py"
)
rebuild_book = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rebuild_book)


def fill(quantity="10", price="100.00", commission="1.00") -> Fill:
    return Fill(Decimal(quantity), Decimal(price), Decimal(commission))


def trade(symbol: str, ref: str, quantity="10", price="100.00", side="BUY") -> Trade:
    return Trade(
        symbol=symbol, side=side, quantity=Decimal(quantity), price=Decimal(price),
        time="20261219-15:09:50", exchange="BATS", commission=Decimal("1.00"),
        order_ref=ref,
    )


def config(**overrides) -> Config:
    """A complete `Config`, overridable per test.

    `main` reads a dozen fields off it and now refuses on two of them, so
    a test that drives `main` needs the whole thing rather than a stub.
    """
    fields = {
        "account_id": "DU000000",
        "allocation_usd": Decimal("10000"),
        "per_position_usd": Decimal("2000"),
        "max_positions": 5,
        "drawdown_limit": Decimal("0.10"),
        "gateway_base": "https://localhost:5000/v1/api",
        "signals_base": "https://signals.invalid",
        "db_path": "",
        "dry_run": True,
        "limit_slippage": Decimal("0.002"),
        "entry_support_band": Decimal("0.025"),
        "min_share_price": Decimal("20"),
        "take_profit": Decimal("0.05"),
        "max_hold_days": 90,
        "healthcheck_url": None,
        "finnhub_key": None,
        "book": "quant",
        "peer_db_paths": (),
    }
    return Config(**(fields | overrides))


def book_db(path: str, positions=(), fills=()) -> None:
    """A book holding `positions` as its pre-halt state and `fills` as its
    own record of the session being recovered."""
    conn = sqlite3.connect(path)
    store.init_schema(conn)
    for symbol, quantity, entry_price in positions:
        conn.execute(
            "insert into positions(symbol,quantity,entry_price,invalidation_level,opened_at)"
            " values(?,?,?,NULL,'2026-11-01T00:00:00')",
            (symbol, quantity, entry_price),
        )
    for symbol, side, ref, quantity, fill_price, fill_source in fills:
        store.log_fill(
            conn, "2026-12-19", symbol, side, ref, None, None,
            fill_price, fill_source, quantity, "1.00",
        )
    conn.commit()
    conn.close()


def run_main(cfg: Config, *, account=None, trades=(), peers=None, argv=("rebuild_book.py",)):
    """(exit code, stdout, stderr) from `main`, with only the collaborators
    that would touch the network or a real broker session mocked."""
    out, err = io.StringIO(), io.StringIO()
    with patch.object(rebuild_book, "load_config", return_value=cfg), \
         patch.object(rebuild_book.broker, "live_positions", return_value=dict(account or {})), \
         patch.object(rebuild_book.broker, "trades", return_value=list(trades)), \
         patch.object(rebuild_book.store, "peer_positions", return_value=dict(peers or {})), \
         patch("sys.argv", list(argv)), \
         contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        exit_code = rebuild_book.main()
    return exit_code, out.getvalue(), err.getvalue()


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

    def test_the_gateways_share_class_spelling_is_not_a_different_symbol(self):
        """IBKR spells BRK-B as BRK B (`broker.ibkr_symbol`, verified against
        the live gateway) and nothing translates back, so compared literally
        every BRK-B ref the broker reports leaves the replay."""
        executions = {"2026-12-02-BRK-B-BUY": fill()}

        kept = rebuild_book.arm_executions(
            executions, {"2026-12-02-BRK-B-BUY": "BRK B"}, "quant",
        )

        self.assertEqual(list(kept), ["2026-12-02-BRK-B-BUY"])

    def test_normalising_the_spelling_still_rejects_a_box_mates_ref(self):
        """`value-ACN` normalises to `value ACN`, which is still not `ACN`."""
        kept = rebuild_book.arm_executions(
            {"2026-12-19-value-ACN-BUY": fill()}, {"2026-12-19-value-ACN-BUY": "ACN"}, "",
        )

        self.assertEqual(kept, {})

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

        self.assertEqual(
            prices["ACN"],
            (Decimal("110.00"), "2026-12-19T00:00:00", "2026-12-19-quant-ACN-BUY"),
        )

    def test_a_hyphenated_symbol_is_priced_under_its_real_name(self):
        executions = {"2026-12-19-quant-BRK-B-BUY": fill(price="410.00")}

        prices = rebuild_book.entry_prices(executions, "quant")

        self.assertEqual(
            prices["BRK-B"],
            (Decimal("410.00"), "2026-12-19T00:00:00", "2026-12-19-quant-BRK-B-BUY"),
        )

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


class TestNetShares(unittest.TestCase):
    """The quantity half of the replay, which `replay_cash` does not track."""

    def test_a_symbol_bought_and_fully_sold_nets_to_zero(self):
        executions = {
            "2026-12-02-ACN-BUY": fill(quantity="10"),
            "2026-12-14-ACN-SELL": fill(quantity="10"),
        }

        self.assertEqual(rebuild_book.net_shares(executions, "quant"), {"ACN": 0})

    def test_a_sell_whose_open_was_never_replayed_nets_negative(self):
        """The 2026-12-20 defect's shape: the close was inside the broker's
        window and the open was not, so the replay sold shares it never
        bought -- a plausible cash figure and an impossible share count."""
        executions = {"2026-12-14-ACN-SELL": fill(quantity="10")}

        self.assertEqual(rebuild_book.net_shares(executions, "quant"), {"ACN": -10})

    def test_both_ref_formats_net_into_the_same_symbol(self):
        executions = {
            "2026-12-02-ACN-BUY": fill(quantity="10"),
            "2026-12-19-quant-ACN-SELL": fill(quantity="4"),
        }

        self.assertEqual(rebuild_book.net_shares(executions, "quant"), {"ACN": 6})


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

    def test_a_symbol_rebought_in_the_same_session_is_unresolvable(self):
        """Sold and re-bought in one rollover -- routine on a book that
        re-ranks the same universe every 10 days. The book held 50, the
        sell recorded an unknown quantity, the re-buy leaves this arm
        holding 60. A negative is not "all of it, none of it, or
        something in between", and `replay_cash` would read it as a sale
        that *charged* the book, so it is refused rather than returned."""
        self.assertIsNone(rebuild_book.resolve_unknown_sell("ACN", {"ACN": 50}, {"ACN": 60}))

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
        local = rebuild_book.store_executions(
            self.conn_with_fills([("AMAT", "SELL", 0, "306.84", "broker")]),
            {"AMAT": 15}, {"AMAT": 15},
        )
        self.assertEqual(local.executions, {})

    def test_limit_fallback_rows_are_attributed_and_still_replayed(self):
        local = rebuild_book.store_executions(
            self.conn_with_fills([("SHAK", "BUY", 73, "67.57488", "limit_fallback")]),
            {}, {"SHAK": 73},
        )
        # The ref, not just a total: the operator has to be able to tell
        # which proposed position carries the worst-case price.
        self.assertEqual(local.fallback_refs, frozenset({"2026-12-19-SHAK-BUY-0"}))
        self.assertEqual(len(local.executions), 1)

    def test_a_confirmed_zero_quantity_buy_is_dropped(self):
        """Unlike a SELL, a BUY has no `resolve_unknown_sell` to resolve it
        against -- `_confirmed_quantity`'s `settled = max(0, min(...))`
        branch can in principle confirm a broker execution of 0 shares,
        never observed on the live book, and it must still be dropped
        rather than replayed as a free fill. `entry_prices` then finds no
        price for the symbol and `main` refuses instead of guessing."""
        local = rebuild_book.store_executions(
            self.conn_with_fills([("MSFT", "BUY", 0, "410.00", "broker")]), {}, {},
        )
        self.assertEqual(local.executions, {})

    def test_no_broker_trades_and_no_local_fills_still_refuses(self):
        """Both sources empty must exit non-zero, as today."""
        local = rebuild_book.store_executions(self.conn_with_fills([]), {}, {})
        self.assertEqual((local.executions, local.fallback_refs), ({}, frozenset()))

    def test_a_dry_runs_simulated_rows_are_never_replayed(self):
        """`run.py` writes a `fills` row for every dry-run order, at the
        submitted quantity with the limit as the fill price and commission
        0. Replaying those spends cash the book never spent and prices
        positions off an order that never existed -- and for quant the
        live stop is recomputed from that entry price every run."""
        local = rebuild_book.store_executions(
            self.conn_with_fills([
                ("ACN", "BUY", 10, "100.00", "broker"),
                ("MSFT", "BUY", 10, "410.00", "simulated"),
            ]),
            {}, {},
        )
        self.assertEqual(list(local.executions), ["2026-12-19-ACN-BUY-0"])
        self.assertEqual(local.simulated, 1)

    def test_a_simulated_row_is_counted_as_simulated_before_its_ref_is_read(self):
        """Check order, pinned because `main` now *refuses* on `no_ref`. A
        dry-run row counted there instead would make a book unrecoverable
        for having gone through dry run, which both new arms do before they
        trade."""
        local = rebuild_book.store_executions(
            self.conn_with_fills([("MSFT", "BUY", 10, "410.00", "simulated")]), {}, {},
        )
        conn = self.conn_with_fills([])
        store.log_fill(conn, "2026-12-19", "MSFT", "BUY", "", None, None,
                       "410.00", "simulated", 10, "1.00")

        self.assertEqual((local.simulated, local.no_ref), (1, 0))
        unkeyable = rebuild_book.store_executions(conn, {}, {})
        self.assertEqual((unkeyable.simulated, unkeyable.no_ref), (1, 0))

    def test_an_unresolvable_sell_is_dropped_and_named(self):
        """Dropped rather than replayed as a negative notional, and named
        rather than dropped in silence: it leaves the replayed cash
        understated by the sale's proceeds.

        Carried as (ref, symbol) rather than the symbol alone, because
        whether the proceeds are *really* missing depends on whether the
        broker reported that ref -- and only the ref can ask."""
        local = rebuild_book.store_executions(
            self.conn_with_fills([("ACN", "SELL", 0, "101.10", "broker")]),
            {"ACN": 50}, {"ACN": 60},
        )
        self.assertEqual(local.executions, {})
        self.assertEqual(local.unresolvable_sells, (("2026-12-19-ACN-SELL-0", "ACN"),))


class TestMergeExecutions(unittest.TestCase):
    """The local table is the base, the broker's trade list is the overlay.

    Each source is kept for the one thing it is good at: the local table
    covers every session the book has traded, the broker knows what was
    actually paid for the sessions still inside its window.
    """

    def test_the_broker_reprices_a_ref_both_sources_have(self):
        """`run.py` can only record the limit and a commission of 0 when the
        broker reports no execution at confirmation time; the trade list
        later reports both for real."""
        merged = rebuild_book.merge_executions(
            {"2026-12-14-ACN-BUY": fill(price="100.00", commission="0")},
            {"2026-12-14-ACN-BUY": fill(price="99.14", commission="1.00")},
        )

        self.assertEqual(merged["2026-12-14-ACN-BUY"].price, Decimal("99.14"))
        self.assertEqual(merged["2026-12-14-ACN-BUY"].commission, Decimal("1.00"))

    def test_a_ref_outside_the_brokers_window_keeps_its_local_row(self):
        merged = rebuild_book.merge_executions(
            {"2026-12-02-ACN-BUY": fill(price="100.00")},
            {"2026-12-14-SHAK-BUY": fill(price="49.50")},
        )

        self.assertEqual(sorted(merged), ["2026-12-02-ACN-BUY", "2026-12-14-SHAK-BUY"])
        self.assertEqual(merged["2026-12-02-ACN-BUY"].price, Decimal("100.00"))

    def test_a_known_commission_survives_a_broker_row_that_reports_none(self):
        """`fills_by_ref` folds an absent or unparseable commission to 0 by
        design, so a 0 there means *unreported* as often as it means free.
        Taking it over a recorded one understates the cost in the single
        number the drawdown kill switch reads."""
        merged = rebuild_book.merge_executions(
            {"2026-12-14-ACN-BUY": fill(price="100.00", commission="1.00")},
            {"2026-12-14-ACN-BUY": fill(price="99.14", commission="0")},
        )

        self.assertEqual(merged["2026-12-14-ACN-BUY"].price, Decimal("99.14"))
        self.assertEqual(merged["2026-12-14-ACN-BUY"].commission, Decimal("1.00"))

    def test_a_ref_only_the_broker_reports_is_still_replayed(self):
        """The runner crashing between placing an order and writing its
        `fills` row leaves the broker as the only source for it."""
        merged = rebuild_book.merge_executions({}, {"2026-12-14-SHAK-BUY": fill()})

        self.assertEqual(list(merged), ["2026-12-14-SHAK-BUY"])

    def test_an_unknown_quantity_sell_resolves_the_same_whichever_source_prices_it(self):
        """The live incident's shape: SWKS and PNR closed in full inside the
        broker's window, so it reprices both; AMAT's sell never filled and
        is reported by neither, so it stays dropped. Merging must not move
        any of the three."""
        conn = sqlite3.connect(":memory:")
        store.init_schema(conn)
        for symbol in ("SWKS", "PNR", "AMAT"):
            store.log_fill(
                conn, "2026-12-14", symbol, "SELL", f"2026-12-14-{symbol}-SELL",
                None, None, "100.00", "broker", 0, "1.00",
            )
        local = rebuild_book.store_executions(
            conn, {"SWKS": 63, "PNR": 71, "AMAT": 15}, {"AMAT": 15},
        )

        merged = rebuild_book.merge_executions(local.executions, {
            "2026-12-14-SWKS-SELL": fill(quantity="63", price="101.10"),
            "2026-12-14-PNR-SELL": fill(quantity="71", price="52.40"),
        })

        self.assertEqual(merged["2026-12-14-SWKS-SELL"].quantity, Decimal("63"))
        self.assertEqual(merged["2026-12-14-PNR-SELL"].quantity, Decimal("71"))
        self.assertNotIn("2026-12-14-AMAT-SELL", merged)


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

    def test_the_quant_stop_is_runner_quants_own_function(self):
        """Expressed in two places, the two drift. `runner/quant.py` is
        the one the live book stops out on."""
        cfg = load_config({"ROBOFOLIO_BOOK": "quant", "ROBOFOLIO_QUANT_STOP": "0.15"})
        with patch.object(rebuild_book.quant, "stop_price", return_value=Decimal("7")) as stub:
            level = rebuild_book.invalidation_for("quant", "AMAT", Decimal("328.87"), cfg)
        self.assertEqual(level, Decimal("7"))
        stub.assert_called_once_with(Decimal("328.87"), cfg.quant_stop)
        self.assertEqual(
            rebuild_book.invalidation_for("quant", "AMAT", Decimal("328.87"), cfg),
            quant.stop_price(Decimal("328.87"), cfg.quant_stop),
        )

    def test_the_default_fetcher_is_resolved_when_called_not_when_defined(self):
        """Bound as a default argument it is captured at definition time,
        so patching the module attribute does not intercept it -- which is
        how a test run reached the real signals service and sat in its
        retries for four minutes."""
        cfg = load_config({"ROBOFOLIO_BOOK": "signal"})
        with patch.object(rebuild_book, "fetch_invalidation", return_value=Decimal("1.23")):
            level = rebuild_book.invalidation_for("signal", "AAPL", Decimal("100"), cfg)
        self.assertEqual(level, Decimal("1.23"))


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
            book_db(
                db_path,
                positions=[("SWKS", 63, "90.00")],
                fills=[("SWKS", "SELL", "2026-12-19-SWKS-SELL", 0, "100.00", "broker")],
            )
            # `book="quant"` rather than the empty name this test first
            # used: `main` now refuses an unidentified book outright. The
            # unnamed ref above is still this book's own pre-2026-12-19
            # history, so the wiring under test is unchanged.
            cfg = config(
                db_path=db_path, book="quant", peer_db_paths=("/tmp/ignored-peer.db",),
            )
            exit_code, printed, _ = run_main(
                cfg, account={"SWKS": 10}, trades=[], peers={"SWKS": 10},
            )

        self.assertEqual(exit_code, 0)  # dry run; nothing written
        match = re.search(r"cash\s+\S+\s*->\s*([0-9.]+)", printed)
        self.assertIsNotNone(match, printed)
        self.assertEqual(Decimal(match.group(1)), Decimal("16299.00"))


class TestMainMergesBothSources(unittest.TestCase):
    """The 2026-12-20 defect: `main` picked one source instead of both.

    The broker's trade list does not reach back far. Run against the live
    quant box it returned 44 rows covering only the 2026-12-14 session --
    not the 2026-12-02 opens, not the 11th -- while the local `fills` table
    covered all three. Preferring the broker replayed 19 buys and 18 sells
    instead of 40 and 19, and proposed 100,960.77 of cash against a true
    -7,136.94: wrong by about the whole allocation, because every
    2026-12-02 purchase was invisible.

    It exited 1 only by luck. One held position (AMAT) had been opened on
    the 2nd and so had no BUY inside the window, tripping the "held but no
    BUY execution found" refusal. Every held position opened *inside* the
    window and the tool exits 0 on a six-figure error, which `--apply`
    then writes -- which is the shape this test uses.
    """

    def test_a_history_longer_than_the_brokers_window_is_replayed_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(
                db_path,
                positions=[("ACN", 10, "100.00"), ("AMAT", 5, "200.00")],
                fills=[
                    ("ACN", "BUY", "2026-12-02-ACN-BUY", 10, "100.00", "broker"),
                    ("AMAT", "BUY", "2026-12-02-AMAT-BUY", 5, "200.00", "broker"),
                    ("ACN", "SELL", "2026-12-14-ACN-SELL", 10, "110.00", "broker"),
                    ("AMAT", "SELL", "2026-12-14-AMAT-SELL", 5, "210.00", "broker"),
                    ("SHAK", "BUY", "2026-12-14-SHAK-BUY", 20, "50.00", "broker"),
                ],
            )
            exit_code, printed, err = run_main(
                config(db_path=db_path),
                # Only SHAK is still held, and it was opened inside the
                # window -- so nothing refuses on an unpriceable position.
                account={"SHAK": 20},
                # The window reaches the 14th and no further.
                trades=[
                    trade("ACN", "2026-12-14-ACN-SELL", "10", "110.50", side="SELL"),
                    trade("AMAT", "2026-12-14-AMAT-SELL", "5", "210.50", side="SELL"),
                    trade("SHAK", "2026-12-14-SHAK-BUY", "20", "49.50"),
                ],
            )

        self.assertEqual(exit_code, 0, err)
        # The broker alone sees 1 buy: the two 2026-12-02 opens are outside
        # its window and exist only in the local table.
        self.assertIn("3 buys, 2 sells", printed)
        match = re.search(r"cash\s+\S+\s*->\s*([0-9.]+)", printed)
        self.assertIsNotNone(match, printed)
        # 10000 -1001 -1001 (the 12-02 opens, local-only) +1104 +1051.50
        # (the 12-14 closes, repriced by the broker) -991 (the 12-14 open,
        # likewise). Preferring the broker proposes 11164.50 and exits 0.
        self.assertEqual(Decimal(match.group(1)), Decimal("9162.50"))
        # And the broker's prices, not the book's recorded ones, are what
        # got replayed: at the local 110.00/210.00/50.00 it would be
        # 9160.00.
        self.assertNotEqual(Decimal(match.group(1)), Decimal("9160.00"))


class TestAnEarlierUnknownSellSurvivesARebuild(unittest.TestCase):
    """2026-12-29: the live dry run proposed cash 9,109.82 short.

    SWKS and PNR were sold on 2026-12-14 with an unconfirmed quantity. The
    2026-12-20 rebuild removed both from `positions`, so differencing the
    current book against the broker read each as a sale of nothing.
    """

    FILLS = [
        ("SWKS", "BUY", "2026-12-02-SWKS-BUY", 63, "78.00", "broker"),
        ("SWKS", "SELL", "2026-12-14-SWKS-SELL", 0, "80.00", "limit_fallback"),
    ]

    def run_with(self, *, positions=(), fills=None, account=None, trades=(), argv=()):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, positions=positions, fills=self.FILLS if fills is None else fills)
            result = run_main(config(db_path=db_path), account=account or {}, trades=trades,
                              argv=("rebuild_book.py", *argv))
            conn = sqlite3.connect(db_path)
            rows = dict((r[0], r[1:]) for r in conn.execute(
                "select ref, quantity, fill_price, fill_source from fills"))
            cash = conn.execute("select value from state where key='uninvested'").fetchone()
            conn.close()
        return (*result, rows, cash)

    def test_the_quantity_comes_from_what_was_bought(self):
        code, printed, err, _rows, _cash = self.run_with()
        self.assertEqual(code, 0, err)
        # 10000 - (63*78 + 1) + (63*80 - 1)
        self.assertIn("-> 10124.00", printed)
        self.assertNotIn("do not match the holding", printed)

    def test_an_unfilled_order_retried_later_resolves_to_nothing(self):
        # AMAT: the 14th's sell never filled and the 21st's did.
        code, printed, err, _rows, _cash = self.run_with(fills=[
            ("AMAT", "BUY", "2026-12-02-AMAT-BUY", 15, "300.00", "broker"),
            ("AMAT", "SELL", "2026-12-14-AMAT-SELL", 0, "306.00", "limit_fallback"),
            ("AMAT", "SELL", "2026-12-21-AMAT-SELL", 15, "312.00", "broker"),
        ])
        self.assertEqual(code, 0, err)
        self.assertIn("1 buys, 1 sells", printed)
        self.assertIn("-> 10178.00", printed)

    def test_a_retry_only_the_broker_can_quantify_is_not_counted_twice(self):
        code, printed, err, _rows, _cash = self.run_with(
            positions=[("AMAT", 15, "300.00")],
            fills=[
                ("AMAT", "BUY", "2026-12-02-AMAT-BUY", 15, "300.00", "broker"),
                ("AMAT", "SELL", "2026-12-14-AMAT-SELL", 0, "306.00", "limit_fallback"),
                ("AMAT", "SELL", "2026-12-21-AMAT-SELL", 0, "312.00", "limit_fallback"),
            ],
            trades=[trade("AMAT", "2026-12-21-AMAT-SELL", "15", "312.00", side="SELL")],
        )
        self.assertEqual(code, 0, err)
        self.assertIn("-> 10178.00", printed)

    def test_two_unknown_sells_of_one_symbol_are_named_not_guessed(self):
        _code, printed, _err, _rows, _cash = self.run_with(fills=[
            ("SWKS", "BUY", "2026-12-02-SWKS-BUY", 63, "78.00", "broker"),
            ("SWKS", "SELL", "2026-12-14-SWKS-SELL", 0, "80.00", "limit_fallback"),
            ("SWKS", "SELL", "2026-12-15-SWKS-SELL", 0, "81.00", "limit_fallback"),
        ])
        self.assertIn("missing from the replay: SWKS, SWKS", printed)

    def test_apply_refuses_while_the_shares_do_not_add_up(self):
        # CE: 100 bought on record, 117 sold. Cash is wrong by 17 shares.
        fills = [
            ("CE", "BUY", "2026-12-14-CE-BUY", 100, "42.51", "broker"),
            ("CE", "SELL", "2026-12-24-CE-SELL", 117, "44.13", "broker"),
        ]
        code, _printed, err, _rows, cash = self.run_with(fills=fills, argv=("--apply",))
        self.assertEqual(code, 1)
        self.assertIn("CE -17/0", err)
        self.assertIsNone(cash)
        code, _printed, err, _rows, cash = self.run_with(
            fills=fills, argv=("--apply", "--accept-drift"))
        self.assertEqual(code, 0, err)
        self.assertIsNotNone(cash)

    def test_apply_corrects_the_fill_rows_it_replayed(self):
        """Otherwise the next run finds the broker disagreeing with a stale
        row and settles the same sale into cash a second time."""
        code, _printed, err, rows, _cash = self.run_with(
            trades=[trade("SWKS", "2026-12-14-SWKS-SELL", "63", "80.05", side="SELL")],
            argv=("--apply",))
        self.assertEqual(code, 0, err)
        self.assertEqual(rows["2026-12-14-SWKS-SELL"], (63, "80.05", "broker"))
        self.assertEqual(rows["2026-12-02-SWKS-BUY"], (63, "78.00", "broker"))


class TestMainKeepsThisArmsOwnRows(unittest.TestCase):
    """A ref in this book's own `fills` table is this arm's, whatever the
    broker calls the symbol.

    `arm_executions`'s symbol cross-check exists to reject a *box-mate's*
    ref. IBKR spells a share class with a space where the universe uses a
    hyphen (`runner/broker.py:ibkr_symbol`: BRK-B is BRK B, verified
    against the live gateway) and nothing translates back, so applying that
    check to this arm's own rows drops them -- and the merge made it worse,
    because the broker's symbol was written over the book's own.

    The trigger correlates with the tool's own use: a held BRK-B makes
    `run.py`'s reconciliation compare {BRK-B: 10} against {BRK B: 10} and
    halt, which is exactly when someone reaches for this tool.
    """

    def test_the_brokers_share_class_spelling_does_not_drop_the_local_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(
                db_path,
                positions=[("BRK-B", 10, "100.00"), ("ACN", 10, "50.00")],
                fills=[
                    ("BRK-B", "BUY", "2026-12-02-BRK-B-BUY", 10, "100.00", "broker"),
                    ("BRK-B", "SELL", "2026-12-14-BRK-B-SELL", 10, "110.00", "broker"),
                    ("ACN", "BUY", "2026-12-14-ACN-BUY", 10, "50.00", "broker"),
                ],
            )
            exit_code, printed, err = run_main(
                config(db_path=db_path),
                account={"ACN": 10},
                trades=[
                    # The gateway's own spelling, which is what `trades`
                    # reports and what the overlay writes over the book's.
                    trade("BRK B", "2026-12-14-BRK-B-SELL", "10", "110.00", side="SELL"),
                    trade("ACN", "2026-12-14-ACN-BUY", "10", "50.00"),
                ],
            )

        self.assertEqual(exit_code, 0, err)
        match = re.search(r"cash\s+\S+\s*->\s*([0-9.]+)", printed)
        self.assertIsNotNone(match, printed)
        # 10000 -1001 (the BRK-B open) +1099 (its close) -501 (the ACN
        # open). Dropping the close on the spelling gives 8498.00.
        self.assertEqual(Decimal(match.group(1)), Decimal("9597.00"))
        self.assertIn("2 buys, 1 sells", printed)

    def test_a_spelling_mismatch_does_not_turn_a_refusal_into_a_proposal(self):
        """The worse half. With BRK-B the only symbol traded, dropping the
        ref the broker reports used to leave nothing and refuse; carrying
        the local-only rows forward turns that refusal into exit 0 on a
        number missing a whole close."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(
                db_path,
                positions=[("BRK-B", 10, "100.00")],
                fills=[
                    ("BRK-B", "BUY", "2026-12-02-BRK-B-BUY", 10, "100.00", "broker"),
                    ("BRK-B", "SELL", "2026-12-14-BRK-B-SELL", 10, "110.00", "broker"),
                ],
            )
            exit_code, printed, err = run_main(
                config(db_path=db_path), account={},
                trades=[trade("BRK B", "2026-12-14-BRK-B-SELL", "10", "110.00", side="SELL")],
            )

        self.assertEqual(exit_code, 0, err)
        match = re.search(r"cash\s+\S+\s*->\s*([0-9.]+)", printed)
        self.assertIsNotNone(match, printed)
        self.assertEqual(Decimal(match.group(1)), Decimal("10098.00"))

    def test_a_genuine_symbol_contradiction_is_named_rather_than_dropped(self):
        """Not a spelling difference: the broker says this ref traded some
        other instrument entirely. The row stays in the replay -- this
        arm's own table is what says the ref is this arm's -- and the
        disagreement is printed, because a recovery proposal that hides a
        contradiction is the failure this tool exists to undo."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "2026-12-14-ACN-BUY", 10, "100.00", "broker"),
            ])
            exit_code, printed, err = run_main(
                config(db_path=db_path), account={"ACN": 10},
                trades=[trade("MSFT", "2026-12-14-ACN-BUY", "10", "99.00")],
            )

        self.assertEqual(exit_code, 0, err)
        self.assertIn("MSFT", printed)

    def test_a_contradicted_ref_is_not_priced_from_the_row_that_contradicts_it(self):
        """A ref the broker maps to a different instrument is a broken
        ref-to-trade mapping, which makes the price on that same row as
        untrustworthy as the symbol on it. Inheriting the price while
        rejecting the symbol is the one combination that cannot be right --
        and would price an ACN position off MSFT's fill.

        So the overlay is skipped entirely and the local row is kept whole,
        price and commission included."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "2026-12-14-ACN-BUY", 10, "100.00", "broker"),
            ])
            exit_code, printed, err = run_main(
                config(db_path=db_path), account={"ACN": 10},
                trades=[trade("MSFT", "2026-12-14-ACN-BUY", "10", "99.00")],
            )

        self.assertEqual(exit_code, 0, err)
        match = re.search(r"cash\s+\S+\s*->\s*([0-9.]+)", printed)
        self.assertIsNotNone(match, printed)
        # The book's own 100.00, not the broker's 99.00 (which would give
        # 9009.00 -- a price taken from the MSFT row).
        self.assertEqual(Decimal(match.group(1)), Decimal("8999.00"))
        acn = next(line for line in printed.splitlines() if "ACN" in line and "@" in line)
        self.assertIn("100.00", acn)
        # And the report must not count it as repriced, because it was not.
        self.assertIn("0 repriced", printed)

    def test_a_contradiction_is_announced_even_when_the_local_row_was_excluded(self):
        """The blind spot in skipping the overlay. Dropping the broker row
        and announcing the contradiction only for refs that reached the
        replay means a ref excluded from *both* -- excluded locally as
        simulated, dropped from the overlay as contradicted -- leaves the
        replay with no print, no warning and no refusal.

        It takes two anomalies at once, but a silently dropped
        broker-reported execution is the exact failure class this tool
        exists to undo."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "2026-12-14-ACN-BUY", 10, "100.00", "broker"),
                ("MSFT", "BUY", "2026-12-14-MSFT-BUY", 10, "410.00", "simulated"),
            ])
            exit_code, printed, err = run_main(
                config(db_path=db_path), account={"ACN": 10},
                trades=[
                    trade("ACN", "2026-12-14-ACN-BUY", "10", "99.00"),
                    trade("AAPL", "2026-12-14-MSFT-BUY", "10", "400.00"),
                ],
            )

        self.assertEqual(exit_code, 0, err)
        contradiction = next(
            (line for line in printed.splitlines() if "2026-12-14-MSFT-BUY" in line), "",
        )
        self.assertIn("MSFT", contradiction)
        self.assertIn("AAPL", contradiction)


class TestMainRefusesRatherThanProposing(unittest.TestCase):
    """The failure mode every one of these shares: a plausible-looking
    proposal and exit 0. The tool is read by a human deciding whether to
    `--apply`, so a wrong number it does not name is worse than a refusal.
    """

    def test_an_unidentified_book_refuses_before_touching_the_broker(self):
        """`ROBOFOLIO_BOOK` lives in `~/.env.<arm>`. Sourcing one fewer
        file leaves it empty, which routes every quant position to the
        signals service and writes NULL stops -- exactly what deriving the
        stop from the entry price was meant to prevent."""
        def explode(*_args, **_kwargs):
            raise AssertionError("a misconfigured run must not reach the broker")

        out, err = io.StringIO(), io.StringIO()
        with patch.object(rebuild_book, "load_config",
                          return_value=config(book="", db_path="/tmp/unused.db")), \
             patch.object(rebuild_book.broker, "live_positions", side_effect=explode), \
             patch.object(rebuild_book.broker, "trades", side_effect=explode), \
             patch("sys.argv", ["rebuild_book.py"]), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exit_code = rebuild_book.main()

        self.assertEqual(exit_code, 1)
        self.assertIn("ROBOFOLIO_BOOK", err.getvalue())

    def test_an_unset_db_path_refuses(self):
        """It defaults to `""`, which sqlite would happily take."""
        exit_code, _out, err = run_main(config(db_path=""))

        self.assertEqual(exit_code, 1)
        self.assertIn("ROBOFOLIO_DB_PATH", err)

    def test_the_inputs_that_determine_the_proposal_are_echoed_first(self):
        """Replayed cash is `allocation - buys + sells` against one
        database. Both come from the environment and both have a default
        that produces a plausible figure, so the proposal is unreadable
        without them."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("SHAK", "BUY", "2026-12-19-quant-SHAK-BUY", 73, "67.57488", "broker"),
            ])
            exit_code, printed, _err = run_main(
                config(db_path=db_path, allocation_usd=Decimal("12000")),
                account={"SHAK": 73},
            )

        self.assertEqual(exit_code, 0)
        self.assertIn(db_path, printed)
        self.assertIn("12000", printed)
        self.assertIn("quant", printed)

    def test_negative_replayed_cash_refuses(self):
        """A negative uninvested balance is not a recoverable book. Left
        at the default allocation against the live quant book's real
        executions, the proposal was -91,072.41624 and exit 0."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("SHAK", "BUY", "2026-12-19-quant-SHAK-BUY", 1000, "100.00", "broker"),
            ])
            exit_code, _printed, err = run_main(config(db_path=db_path), account={})

        self.assertEqual(exit_code, 1)
        self.assertIn("negative", err)

    def test_a_trade_list_holding_only_a_box_mates_trades_says_so(self):
        """"The broker reports no executions" is a different diagnosis
        from "the broker reported someone else's", and sends the operator
        looking in the wrong place."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path)
            exit_code, _printed, err = run_main(
                config(db_path=db_path),
                account={"ACN": 10},
                trades=[trade("ACN", "2026-12-19-value-ACN-BUY")],
            )

        self.assertEqual(exit_code, 1)
        self.assertIn("none of them this arm's", err)
        self.assertNotIn("neither the broker nor", err)

    def test_a_row_of_this_arms_own_that_cannot_reach_the_replay_refuses(self):
        """The invariant that catches the whole class the 2026-12-20 defect
        belongs to: every replayable row in this book's own `fills` table
        must reach the replay. Preferring the broker dropped 21 of 40 buys
        and this refuses on that directly, rather than waiting for one held
        position to trip the pricing guard by luck.

        Driven here with a ref too short to parse, which is the one way a
        row of this arm's own can still fail to arrive."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "2026-12-19-quant-ACN-BUY", 10, "100.00", "broker"),
                ("MSFT", "BUY", "2026-12-19-BUY", 10, "410.00", "broker"),
            ])
            exit_code, _printed, err = run_main(
                config(db_path=db_path), account={"ACN": 10},
            )

        self.assertEqual(exit_code, 1)
        self.assertIn("2026-12-19-BUY", err)

    def test_a_row_this_arms_own_table_cannot_key_refuses(self):
        """The other half of the same invariant. A `fills` row with an empty
        `ref` cannot be keyed into the dict every consumer expects, so it is
        history this book knows it has and knows it cannot replay.

        Measured: a BUY with no ref whose position was later fully closed
        leaves the replay crediting the sale and never charging the
        purchase -- 11099.00 against a true 10098.00, exit 0, hinted at
        only by '1 with no ref' and the advisory drift line."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "", 10, "100.00", "broker"),
                ("ACN", "SELL", "2026-12-14-ACN-SELL", 10, "110.00", "broker"),
            ])
            exit_code, _printed, err = run_main(config(db_path=db_path), account={})

        self.assertEqual(exit_code, 1)
        self.assertIn("no ref", err)

    def test_a_refusal_still_shows_what_each_source_contributed(self):
        """A refusal that does not show its working sends an operator to the
        database by hand, which is the thing this tool exists to avoid."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "", 10, "100.00", "broker"),
                ("ACN", "SELL", "2026-12-14-ACN-SELL", 10, "110.00", "broker"),
            ])
            exit_code, printed, _err = run_main(config(db_path=db_path), account={})

        self.assertEqual(exit_code, 1)
        self.assertIn("local fills table", printed)
        self.assertIn("broker trade list", printed)


class TestMainReportsWhatItReplayed(unittest.TestCase):
    def test_simulated_rows_are_excluded_from_the_replay_and_counted(self):
        """The two new arms both go through dry run before they trade, so
        both will carry `simulated` rows before their first real order."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("SHAK", "BUY", "2026-12-19-quant-SHAK-BUY", 73, "67.57488", "broker"),
                ("MSFT", "BUY", "2026-12-19-quant-MSFT-BUY", 10, "410.00", "simulated"),
            ])
            exit_code, printed, _err = run_main(
                config(db_path=db_path), account={"SHAK": 73},
            )

        self.assertEqual(exit_code, 0)
        match = re.search(r"cash\s+\S+\s*->\s*([0-9.]+)", printed)
        self.assertIsNotNone(match, printed)
        # 10000 - 73 x 67.57488 - 1. Replaying the simulated BUY takes a
        # further 4,100 out of a book that never placed it.
        self.assertEqual(Decimal(match.group(1)), Decimal("5066.03376"))
        self.assertIn("1 simulated", printed)

    def test_a_position_priced_from_a_recorded_limit_is_marked(self):
        """A `limit_fallback` row carries the limit, not a fill, and a
        commission of 0 -- so it overstates the entry and understates the
        cost at once, and for quant the stop is derived from that same
        price."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("SHAK", "BUY", "2026-12-19-quant-SHAK-BUY", 73, "67.57488", "limit_fallback"),
                ("ACN", "BUY", "2026-12-19-quant-ACN-BUY", 10, "100.00", "broker"),
            ])
            exit_code, printed, _err = run_main(
                config(db_path=db_path), account={"SHAK": 73, "ACN": 10},
            )

        self.assertEqual(exit_code, 0)
        shak = next(line for line in printed.splitlines() if "SHAK" in line and "@" in line)
        acn = next(line for line in printed.splitlines() if "ACN" in line and "@" in line)
        self.assertIn("limit", shak)
        self.assertNotIn("limit", acn)

    def test_a_limit_priced_row_the_broker_reprices_is_not_marked(self):
        """`limit_fallback` describes the local row, not the merged one. Once
        the broker's own execution is overlaid, the price is a fill rather
        than a worst case and marking it sends the operator chasing a
        caveat that no longer applies."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("SHAK", "BUY", "2026-12-19-quant-SHAK-BUY", 73, "67.57488", "limit_fallback"),
            ])
            exit_code, printed, _err = run_main(
                config(db_path=db_path), account={"SHAK": 73},
                trades=[trade("SHAK", "2026-12-19-quant-SHAK-BUY", "73", "67.11")],
            )

        self.assertEqual(exit_code, 0)
        shak = next(line for line in printed.splitlines() if "SHAK" in line and "@" in line)
        self.assertIn("67.11", shak)
        self.assertNotIn("limit", shak)

    def test_each_sources_contribution_is_reported_not_which_one_won(self):
        """An operator approving `--apply` is approving two claims at once:
        that the history is complete, and that the prices are real. One
        line naming a single winning source states neither."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "2026-12-02-ACN-BUY", 10, "100.00", "limit_fallback"),
                ("SHAK", "BUY", "2026-12-14-SHAK-BUY", 20, "50.00", "limit_fallback"),
            ])
            exit_code, printed, _err = run_main(
                config(db_path=db_path), account={"ACN": 10, "SHAK": 20},
                trades=[trade("SHAK", "2026-12-14-SHAK-BUY", "20", "49.50")],
            )

        self.assertEqual(exit_code, 0)
        self.assertIn("local fills table", printed)
        self.assertIn("broker trade list", printed)
        # One of the two local rows was repriced, so only the other is
        # still carrying a recorded limit.
        self.assertRegex(printed, r"1 repriced")
        self.assertRegex(printed, r"1 priced at a recorded limit")

    def test_a_box_mates_refs_are_not_counted_as_gaps_in_this_arms_table(self):
        """The trade list is account-wide, so counting its refs against this
        arm's local table reports a hole where there is none."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "2026-12-19-quant-ACN-BUY", 10, "100.00", "broker"),
            ])
            exit_code, printed, _err = run_main(
                config(db_path=db_path), account={"ACN": 10},
                trades=[
                    trade("ACN", "2026-12-19-quant-ACN-BUY", "10", "99.00"),
                    trade("MSFT", "2026-12-19-value-MSFT-BUY", "10", "410.00"),
                ],
            )

        self.assertEqual(exit_code, 0)
        self.assertIn("0 the local table never recorded", printed)

    def test_a_quantity_the_broker_disagrees_with_is_named(self):
        """`run.py` records the *submitted* quantity when the broker reported
        no execution at confirmation time, so a local quantity above the
        broker's is the partial-fill-then-expiry shape and the broker is
        right -- but 500 of notional moving silently is not something an
        operator should have to derive from the cash figure."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(db_path, fills=[
                ("ACN", "BUY", "2026-12-14-ACN-BUY", 10, "100.00", "limit_fallback"),
            ])
            exit_code, printed, err = run_main(
                config(db_path=db_path), account={"ACN": 5},
                trades=[trade("ACN", "2026-12-14-ACN-BUY", "5", "99.00")],
            )

        self.assertEqual(exit_code, 0, err)
        disagreement = next(
            (line for line in printed.splitlines() if "2026-12-14-ACN-BUY" in line), "",
        )
        self.assertIn("10", disagreement)
        self.assertIn("5", disagreement)


class TestMainTrustsTheUnresolvableSellWarning(unittest.TestCase):
    """A caveat an operator cannot trust is worse than none.

    `unresolvable_sells` is computed before the merge. Where the broker
    then supplies that very ref, the sale *is* replayed and the warning
    that its proceeds are missing is false -- in exactly the case the merge
    was written to fix.
    """

    def book(self, db_path: str) -> None:
        """A symbol sold and re-bought in one session: the book held 50, the
        sell recorded an unknown quantity, this arm now holds 60."""
        book_db(
            db_path,
            positions=[("ACN", 50, "100.00")],
            fills=[
                ("ACN", "BUY", "2026-12-02-ACN-BUY", 50, "100.00", "broker"),
                ("ACN", "SELL", "2026-12-14-ACN-SELL", 0, "110.00", "broker"),
                ("ACN", "BUY", "2026-12-14-quant-ACN-BUY", 60, "105.00", "broker"),
            ],
        )

    def test_the_warning_is_suppressed_where_the_broker_supplied_the_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            self.book(db_path)
            exit_code, printed, err = run_main(
                config(db_path=db_path, allocation_usd=Decimal("20000")),
                account={"ACN": 60},
                trades=[
                    trade("ACN", "2026-12-14-ACN-SELL", "50", "110.00", side="SELL"),
                    trade("ACN", "2026-12-14-quant-ACN-BUY", "60", "105.00"),
                ],
            )

        self.assertEqual(exit_code, 0, err)
        self.assertNotIn("missing from the replay", printed)

    def test_a_rebuy_is_resolved_from_what_was_bought(self):
        """110 bought and 60 still held is 50 sold, whatever the broker's
        window reaches. The positions table alone cannot say that."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            self.book(db_path)
            exit_code, printed, err = run_main(
                config(db_path=db_path, allocation_usd=Decimal("20000")),
                account={"ACN": 60}, trades=[],
            )

        self.assertEqual(exit_code, 0, err)
        self.assertNotIn("missing from the replay", printed)
        # 20000 - 5001 + 5499 - 6301
        self.assertIn("-> 14197.00", printed)

    def test_the_warning_still_fires_where_neither_source_can_say(self):
        """No BUY row: the position is older than the `fills` table."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "book.db")
            book_db(
                db_path,
                positions=[("ACN", 50, "100.00")],
                fills=[
                    ("ACN", "SELL", "2026-12-14-ACN-SELL", 0, "110.00", "broker"),
                    ("MSFT", "BUY", "2026-12-14-MSFT-BUY", 1, "400.00", "broker"),
                ],
            )
            _code, printed, _err = run_main(
                config(db_path=db_path), account={"ACN": 60, "MSFT": 1}, trades=[],
            )

        self.assertIn("missing from the replay: ACN", printed)


if __name__ == "__main__":
    unittest.main()
