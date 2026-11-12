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

    def test_december_31_stays_open_when_new_years_day_is_a_saturday(self):
        # NYSE Rule 7.2 closes the Exchange on the Friday before a
        # Saturday holiday *unless* unusual business conditions exist,
        # "such as the ending of a monthly or yearly accounting period".
        # The Friday before a Saturday January 1 is always December 31, so
        # the market trades. Verified historically: 2022-01-01 was a
        # Saturday and the NYSE was open on Friday 2021-12-31.
        self.assertTrue(calendar.is_trading_day(date(2027, 12, 31)))  # 2028-01-01 is a Sat
        self.assertTrue(calendar.is_trading_day(date(2032, 12, 31)))  # 2033-01-01 is a Sat
        self.assertTrue(calendar.is_trading_day(date(2021, 12, 31)))  # the observed case

    def test_new_years_day_on_a_sunday_is_observed_on_the_monday(self):
        # 2023-01-01 was a Sunday; the market was closed Monday the 2nd.
        self.assertFalse(calendar.is_trading_day(date(2023, 1, 2)))

    def test_new_years_day_on_a_weekday_is_closed(self):
        self.assertFalse(calendar.is_trading_day(date(2027, 1, 1)))  # a Friday


if __name__ == "__main__":
    unittest.main()
