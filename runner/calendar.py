"""US stock market trading calendar.

Answers one question: is a given date a day the market is open? Also owns
the "what time is it in New York" helper, because the deploy box's system
clock is UTC but the market's trading day is Eastern.

Holidays are computed per-year, not hardcoded to a fixed list of dates:
New Year's Day, MLK Day, Presidents Day, Good Friday, Memorial Day,
Juneteenth, Independence Day, Labor Day, Thanksgiving, and Christmas.

Observance shift: a holiday that falls on a Saturday is observed the
preceding Friday; one that falls on a Sunday is observed the following
Monday. This is the standard federal-holiday shift and the market follows
it for its fixed-date holidays. Good Friday is a market holiday but not a
federal holiday, so it is never shifted -- it closes the market only on
the Friday it actually falls on.

Juneteenth only became a market holiday in 2022, but this runner only ever
asks about present and future dates, so it is handled unconditionally here
rather than gated behind a year check -- simpler, and the gate would never
fire in practice.

Note on the module name: this file is `runner/calendar.py`, registered as
`runner.calendar`, not as a top-level `calendar`. Because Python 3 imports
are absolute by default, a plain `import calendar` anywhere else in this
package -- including other modules inside `runner/` -- still resolves to
the stdlib module, not this one. This module itself never does `import
calendar`, so there is no self-shadowing risk here, but if a future change
inside this file needs the stdlib `calendar` module, write `import
calendar` as normal; it will not accidentally import itself.
"""

import datetime
from zoneinfo import ZoneInfo

_EASTERN = ZoneInfo("America/New_York")


def now_et() -> datetime.datetime:
    """Current date and time in the America/New_York zone."""
    return datetime.datetime.now(_EASTERN)


def _observed(d: datetime.date) -> datetime.date:
    """Shift a fixed-date holiday off a weekend per federal observance rules."""
    if d.weekday() == 5:  # Saturday -> preceding Friday
        return d - datetime.timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> following Monday
        return d + datetime.timedelta(days=1)
    return d


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> datetime.date:
    """The nth occurrence (1-indexed) of `weekday` (Mon=0) in `year`-`month`."""
    d = datetime.date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    d += datetime.timedelta(days=offset + 7 * (n - 1))
    return d


def _last_weekday_of_month(year: int, month: int, weekday: int) -> datetime.date:
    """The last occurrence of `weekday` (Mon=0) in `year`-`month`."""
    if month == 12:
        next_month_first = datetime.date(year + 1, 1, 1)
    else:
        next_month_first = datetime.date(year, month + 1, 1)
    d = next_month_first - datetime.timedelta(days=1)
    offset = (d.weekday() - weekday) % 7
    return d - datetime.timedelta(days=offset)


def _easter(year: int) -> datetime.date:
    """Easter Sunday via the anonymous Gregorian algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime.date(year, month, day)


def _market_holidays(year: int) -> set[datetime.date]:
    """All US market holidays observed in `year`."""
    holidays = {
        _observed(datetime.date(year, 1, 1)),  # New Year's Day
        _nth_weekday_of_month(year, 1, 0, 3),  # MLK Day: 3rd Monday of January
        _nth_weekday_of_month(year, 2, 0, 3),  # Presidents Day: 3rd Monday of February
        _easter(year) - datetime.timedelta(days=2),  # Good Friday, not shifted
        _last_weekday_of_month(year, 5, 0),  # Memorial Day: last Monday of May
        _observed(datetime.date(year, 6, 19)),  # Juneteenth
        _observed(datetime.date(year, 7, 4)),  # Independence Day
        _nth_weekday_of_month(year, 9, 0, 1),  # Labor Day: 1st Monday of September
        _nth_weekday_of_month(year, 11, 3, 4),  # Thanksgiving: 4th Thursday of November
        _observed(datetime.date(year, 12, 25)),  # Christmas
    }
    # New Year's Day of the *next* year, when it falls on a Saturday, is
    # observed on the preceding Friday -- which is December 31 of this
    # year. Fold it in here so a same-year holiday lookup still catches it.
    next_new_year_observed = _observed(datetime.date(year + 1, 1, 1))
    if next_new_year_observed.year == year:
        holidays.add(next_new_year_observed)
    return holidays


def is_trading_day(d: datetime.date) -> bool:
    """Is the US stock market open on date `d`?"""
    if d.weekday() >= 5:  # Saturday or Sunday
        return False
    return d not in _market_holidays(d.year)
