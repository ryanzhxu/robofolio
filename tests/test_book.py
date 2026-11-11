import unittest
from decimal import Decimal

from runner import book


class TestBook(unittest.TestCase):
    def test_new_book_equity_equals_allocation(self):
        b = book.Book(uninvested=Decimal("10000"), positions=())
        self.assertEqual(book.equity(b, {}), Decimal("10000"))

    def test_buy_moves_cash_into_a_position(self):
        b = book.Book(Decimal("10000"), ())
        b = book.apply_buy(b, "AAPL", 5, Decimal("355.00"), Decimal("1.00"), Decimal("300"), "2026-11-12")
        self.assertEqual(b.uninvested, Decimal("8224.00"))   # 10000 - (5*355) - 1
        self.assertEqual(book.equity(b, {"AAPL": Decimal("355.00")}), Decimal("9999.00"))

    def test_equity_tracks_price_moves(self):
        b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
        self.assertEqual(book.equity(b, {"AAPL": Decimal("110")}), Decimal("10100"))

    def test_sell_returns_proceeds_net_of_commission(self):
        b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
        b = book.apply_sell(b, "AAPL", 10, Decimal("110"), Decimal("1.00"))
        self.assertEqual(b.positions, ())
        self.assertEqual(b.uninvested, Decimal("10099.00"))

    def test_partial_sell_keeps_remainder(self):
        b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
        b = book.apply_sell(b, "AAPL", 4, Decimal("100"), Decimal("0"))
        self.assertEqual(b.positions[0].quantity, 6)

    def test_partial_buy_records_filled_quantity_only(self):
        # Review Focus #3: book must reflect the actual fill, not the request
        b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 3, Decimal("100"), Decimal("0"), None, "2026-11-12")
        self.assertEqual(b.positions[0].quantity, 3)
        self.assertEqual(b.uninvested, Decimal("9700"))

    def test_buy_into_existing_position_uses_weighted_average_entry_price(self):
        b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
        b = book.apply_buy(b, "AAPL", 10, Decimal("120"), Decimal("0"), Decimal("90"), "2026-11-13")
        self.assertEqual(len(b.positions), 1)
        self.assertEqual(b.positions[0].quantity, 20)
        self.assertEqual(b.positions[0].entry_price, Decimal("110"))
        # Original invalidation_level and opened_at are preserved, not overwritten.
        self.assertEqual(b.positions[0].invalidation_level, None)
        self.assertEqual(b.positions[0].opened_at, "2026-11-12")

    def test_equity_raises_when_a_held_symbol_has_no_price(self):
        b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 1, Decimal("100"), Decimal("0"), None, "2026-11-12")
        with self.assertRaises(KeyError):
            book.equity(b, {})

    def test_sell_raises_when_symbol_is_not_held(self):
        b = book.Book(Decimal("10000"), ())
        with self.assertRaises(ValueError):
            book.apply_sell(b, "AAPL", 1, Decimal("100"), Decimal("0"))

    def test_sell_raises_when_quantity_exceeds_held_quantity(self):
        b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
        with self.assertRaises(ValueError):
            book.apply_sell(b, "AAPL", 11, Decimal("100"), Decimal("0"))


if __name__ == "__main__":
    unittest.main()
