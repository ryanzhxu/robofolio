import unittest
from decimal import Decimal

from runner import killswitch, store


def fresh_conn():
    conn = store.connect(":memory:")
    store.init_schema(conn)
    return conn


class TestDrawdown(unittest.TestCase):
    def test_drawdown_is_zero_at_the_high_water_mark(self):
        self.assertEqual(killswitch.drawdown(Decimal("10000"), Decimal("10000")), Decimal("0"))

    def test_halts_at_exactly_ten_percent(self):
        # boundary: "10% or more" trips
        self.assertTrue(killswitch.should_halt(Decimal("9000"), Decimal("10000"), Decimal("0.10")))

    def test_does_not_halt_just_under_the_limit(self):
        self.assertFalse(killswitch.should_halt(Decimal("9000.01"), Decimal("10000"), Decimal("0.10")))


class TestHalt(unittest.TestCase):
    def test_halt_is_sticky_across_reads(self):
        conn = fresh_conn()
        self.assertFalse(killswitch.is_halted(conn))
        killswitch.trip(conn, "drawdown 10.4%")
        self.assertTrue(killswitch.is_halted(conn))

    def test_is_halted_fails_closed_on_unreadable_state(self):
        # Review Focus #4
        conn = fresh_conn()
        conn.close()  # any read now raises
        self.assertTrue(killswitch.is_halted(conn))

    def test_is_halted_fails_closed_on_uninitialized_schema(self):
        # Second failure mode beyond a closed connection: a connection whose
        # schema was never initialized, so the state table does not exist.
        conn = store.connect(":memory:")
        self.assertTrue(killswitch.is_halted(conn))


class TestHighWaterMark(unittest.TestCase):
    def test_high_water_mark_ratchets_up_only(self):
        conn = fresh_conn()
        self.assertEqual(killswitch.update_high_water_mark(conn, Decimal("10500")), Decimal("10500"))
        self.assertEqual(killswitch.update_high_water_mark(conn, Decimal("10200")), Decimal("10500"))

    def test_read_high_water_mark_returns_default_when_unset(self):
        conn = fresh_conn()
        self.assertEqual(killswitch.read_high_water_mark(conn, Decimal("10000")), Decimal("10000"))


if __name__ == "__main__":
    unittest.main()
