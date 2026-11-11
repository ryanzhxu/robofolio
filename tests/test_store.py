import unittest
from decimal import Decimal

from runner import store


class TestStore(unittest.TestCase):
    def test_init_schema_is_idempotent(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        store.init_schema(conn)  # must not raise

    def test_state_roundtrip(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        self.assertIsNone(store.get_state(conn, "high_water_mark"))
        store.set_state(conn, "high_water_mark", "10000.00")
        self.assertEqual(store.get_state(conn, "high_water_mark"), "10000.00")
        store.set_state(conn, "high_water_mark", "10500.00")
        self.assertEqual(store.get_state(conn, "high_water_mark"), "10500.00")

    def test_log_decision_persists_rows(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        store.log_decision(conn, "2026-11-12", "AAPL", "buy_now", "open", "qty=5")
        rows = conn.execute("SELECT symbol, assessment, action FROM decisions").fetchall()
        self.assertEqual(rows, [("AAPL", "buy_now", "open")])


class TestPositionsPersistence(unittest.TestCase):
    def test_load_positions_is_empty_by_default(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        self.assertEqual(store.load_positions(conn), ())

    def test_save_and_load_positions_roundtrip(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        rows = (
            ("AAPL", 5, "190.25", "185.00", "2026-11-10T14:30:00+00:00"),
            ("MSFT", 2, "410.00", None, "2026-11-11T14:30:00+00:00"),
        )
        store.save_positions(conn, rows)
        self.assertEqual(store.load_positions(conn), rows)

    def test_save_positions_replaces_whole_table_contents(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        store.save_positions(
            conn, (("AAPL", 5, "190.25", "185.00", "2026-11-10T14:30:00+00:00"),)
        )
        new_rows = (("MSFT", 2, "410.00", None, "2026-11-11T14:30:00+00:00"),)
        store.save_positions(conn, new_rows)
        self.assertEqual(store.load_positions(conn), new_rows)

    def test_position_price_survives_as_exact_decimal(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        store.save_positions(
            conn, (("NVDA", 3, "355.07", None, "2026-11-11T14:30:00+00:00"),)
        )
        (row,) = store.load_positions(conn)
        entry_price = row[2]
        self.assertEqual(entry_price, "355.07")
        self.assertEqual(Decimal(entry_price), Decimal("355.07"))


if __name__ == "__main__":
    unittest.main()
