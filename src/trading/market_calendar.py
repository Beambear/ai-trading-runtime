"""NYSE cash-session calendar used by live risk and the scheduler.

Weekday checks alone treat Christmas and other full closes as normal sessions,
and they keep the 13:00 PT close on early-close afternoons.
"""

from __future__ import annotations

from datetime import date, time

# Full-day closures. Extend before the last listed year.
NYSE_HOLIDAYS = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),
        date(2027, 7, 5),
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),
    }
)

# 13:00 ET = 10:00 PT.
EARLY_CLOSE_DAYS = frozenset(
    {
        date(2026, 11, 27),
        date(2026, 12, 24),
        date(2027, 11, 26),
    }
)
EARLY_CLOSE_TIME = time(10, 0)


def is_exchange_holiday(day: date) -> bool:
    return day in NYSE_HOLIDAYS


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and not is_exchange_holiday(day)


def session_close_time(day: date, regular_close: time) -> time:
    if day in EARLY_CLOSE_DAYS:
        return min(regular_close, EARLY_CLOSE_TIME)
    return regular_close
