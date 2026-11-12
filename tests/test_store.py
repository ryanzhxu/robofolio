import sqlite3
import unittest
from decimal import Decimal

from runner import store
from tests.support import FailingConnection, fail_on_state_key


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)
        store.init_schema(self.conn)


class TestStore(StoreTest):
    def test_init_schema_is_idempotent(self):
        store.init_schema(self.conn)  # must not raise

    def test_state_roundtrip(self):
        self.assertIsNone(store.get_state(self.conn, "high_water_mark"))
        store.set_state(self.conn, "high_water_mark", "10000.00")
        self.assertEqual(store.get_state(self.conn, "high_water_mark"), "10000.00")
        store.set_state(self.conn, "high_water_mark", "10500.00")
        self.assertEqual(store.get_state(self.conn, "high_water_mark"), "10500.00")

    def test_log_decision_persists_rows(self):
        store.log_decision(self.conn, "2026-11-12", "AAPL", "buy_now", "open", "qty=5")
        rows = self.conn.execute("SELECT symbol, assessment, action FROM decisions").fetchall()
        self.assertEqual(rows, [("AAPL", "buy_now", "open")])


class TestSetStateMany(StoreTest):
    def test_set_state_many_writes_every_row(self):
        store.set_state_many(self.conn, (("halt_flag", "1"), ("halt_reason", "drawdown 10.4%")))
        self.assertEqual(store.get_state(self.conn, "halt_flag"), "1")
        self.assertEqual(store.get_state(self.conn, "halt_reason"), "drawdown 10.4%")

    def test_a_failure_part_way_through_leaves_no_row_behind(self):
        failing = FailingConnection(self.conn, fail_on_state_key("halt_reason"))

        with self.assertRaises(sqlite3.OperationalError):
            store.set_state_many(
                failing, (("halt_flag", "1"), ("halt_reason", "drawdown 10.4%"))
            )

        self.assertIsNone(store.get_state(self.conn, "halt_flag"))
        self.assertIsNone(store.get_state(self.conn, "halt_reason"))


class TestSaveBook(StoreTest):
    ROWS = (
        ("AAPL", 5, "190.25", "185.00", "2026-11-10T14:30:00+00:00"),
        ("MSFT", 2, "410.00", None, "2026-11-11T14:30:00+00:00"),
    )

    def test_load_positions_is_empty_by_default(self):
        self.assertEqual(store.load_positions(self.conn), ())

    def test_save_and_load_positions_roundtrip(self):
        store.save_book(self.conn, self.ROWS, "8000.00")
        self.assertEqual(store.load_positions(self.conn), self.ROWS)
        self.assertEqual(store.get_state(self.conn, store.UNINVESTED_KEY), "8000.00")

    def test_save_book_replaces_whole_table_contents(self):
        store.save_book(self.conn, self.ROWS, "8000.00")
        new_rows = (("NVDA", 2, "410.00", None, "2026-11-11T14:30:00+00:00"),)
        store.save_book(self.conn, new_rows, "9000.00")
        self.assertEqual(store.load_positions(self.conn), new_rows)
        self.assertEqual(store.get_state(self.conn, store.UNINVESTED_KEY), "9000.00")

    def test_position_price_survives_as_exact_decimal(self):
        store.save_book(
            self.conn, (("NVDA", 3, "355.07", None, "2026-11-11T14:30:00+00:00"),), "1000"
        )
        (row,) = store.load_positions(self.conn)
        entry_price = row[2]
        self.assertEqual(entry_price, "355.07")
        self.assertEqual(Decimal(entry_price), Decimal("355.07"))

    def test_a_failure_between_the_position_write_and_the_cash_write_lands_neither(self):
        # The whole point of one transaction. Two commits would leave the
        # new positions durable beside the old, pre-trade cash figure --
        # an overstatement of equity, so the negative-cash guard cannot
        # see it, and reconciliation cannot either because it compares
        # positions only and the positions are correct.
        store.save_book(self.conn, (("AAPL", 10, "200", None, "2026-11-10T10:00:00"),), "8000")
        failing = FailingConnection(
            self.conn, lambda sql, params: "INSERT INTO state" in sql
        )

        with self.assertRaises(sqlite3.OperationalError):
            store.save_book(
                failing,
                (
                    ("AAPL", 10, "200", None, "2026-11-10T10:00:00"),
                    ("MSFT", 10, "200", None, "2026-11-11T10:00:00"),
                ),
                "6000",
            )

        self.assertEqual(
            store.load_positions(self.conn),
            (("AAPL", 10, "200", None, "2026-11-10T10:00:00"),),
        )
        self.assertEqual(store.get_state(self.conn, store.UNINVESTED_KEY), "8000")


if __name__ == "__main__":
    unittest.main()
