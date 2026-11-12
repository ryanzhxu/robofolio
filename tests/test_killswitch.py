import sqlite3
import unittest
from decimal import Decimal

from runner import killswitch, store
from tests.support import FailingConnection, fail_on_state_key


class ConnTest(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)
        store.init_schema(self.conn)


class TestDrawdown(unittest.TestCase):
    def test_drawdown_is_zero_at_the_high_water_mark(self):
        self.assertEqual(killswitch.drawdown(Decimal("10000"), Decimal("10000")), Decimal("0"))

    def test_halts_at_exactly_ten_percent(self):
        # boundary: "10% or more" trips
        self.assertTrue(killswitch.should_halt(Decimal("9000"), Decimal("10000"), Decimal("0.10")))

    def test_does_not_halt_just_under_the_limit(self):
        self.assertFalse(killswitch.should_halt(Decimal("9000.01"), Decimal("10000"), Decimal("0.10")))


class TestHalt(ConnTest):
    def test_halt_is_sticky_across_reads(self):
        self.assertFalse(killswitch.is_halted(self.conn))
        killswitch.trip(self.conn, "drawdown 10.4%")
        self.assertTrue(killswitch.is_halted(self.conn))

    def test_trip_records_the_reason_alongside_the_flag(self):
        killswitch.trip(self.conn, "drawdown 10.4%")
        self.assertEqual(store.get_state(self.conn, "halt_reason"), "drawdown 10.4%")

    def test_a_failed_reason_write_leaves_no_half_written_halt(self):
        # One transaction: a halt with no recorded reason gives an
        # operator nothing to investigate before clearing it.
        failing = FailingConnection(self.conn, fail_on_state_key("halt_reason"))

        with self.assertRaises(sqlite3.OperationalError):
            killswitch.trip(failing, "drawdown 10.4%")

        self.assertIsNone(store.get_state(self.conn, "halt_flag"))
        self.assertIsNone(store.get_state(self.conn, "halt_reason"))

    def test_is_halted_fails_closed_on_unreadable_state(self):
        # Review Focus #4
        self.conn.close()  # any read now raises
        self.assertTrue(killswitch.is_halted(self.conn))

    def test_is_halted_fails_closed_on_uninitialized_schema(self):
        # Second failure mode beyond a closed connection: a connection whose
        # schema was never initialized, so the state table does not exist.
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        self.assertTrue(killswitch.is_halted(conn))


class TestHighWaterMark(ConnTest):
    def test_high_water_mark_ratchets_up_only(self):
        self.assertEqual(killswitch.update_high_water_mark(self.conn, Decimal("10500")), Decimal("10500"))
        self.assertEqual(killswitch.update_high_water_mark(self.conn, Decimal("10200")), Decimal("10500"))

    def test_read_high_water_mark_returns_default_when_unset(self):
        self.assertEqual(killswitch.read_high_water_mark(self.conn, Decimal("10000")), Decimal("10000"))


if __name__ == "__main__":
    unittest.main()
