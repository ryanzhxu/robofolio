import unittest
from datetime import date

from runner import calendar


class TestTradingCalendar(unittest.TestCase):
    def test_weekend_is_not_a_trading_day(self):
        self.assertFalse(calendar.is_trading_day(date(2026, 11, 14)))  # Saturday
        self.assertFalse(calendar.is_trading_day(date(2026, 11, 15)))  # Sunday

    def test_ordinary_weekday_is_a_trading_day(self):
        self.assertTrue(calendar.is_trading_day(date(2026, 11, 12)))  # Thursday

    def test_fixed_date_holiday(self):
        self.assertFalse(calendar.is_trading_day(date(2026, 12, 25)))  # Christmas, a Friday

    def test_observed_shift_when_holiday_falls_on_weekend(self):
        # 2027-07-04 is a Sunday; observed Monday the 5th
        self.assertFalse(calendar.is_trading_day(date(2027, 7, 5)))

    def test_good_friday_is_closed(self):
        self.assertFalse(calendar.is_trading_day(date(2026, 4, 3)))

    def test_now_et_is_eastern(self):
        self.assertEqual(calendar.now_et().tzinfo.key, "America/New_York")

    def test_new_years_day_shift_crosses_into_prior_year(self):
        # 2028-01-01 is a Saturday, observed the preceding Friday, which is
        # December 31, 2027 -- a date in the *previous* year from the
        # holiday's nominal year. Market must still be closed that day.
        self.assertFalse(calendar.is_trading_day(date(2027, 12, 31)))
        self.assertTrue(calendar.is_trading_day(date(2027, 12, 30)))


if __name__ == "__main__":
    unittest.main()
