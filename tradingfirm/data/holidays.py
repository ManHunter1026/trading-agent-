"""New York Stock Exchange sessions, worked out from its holiday rules. One-off closures (a storm, a day
of mourning) can't be known in advance; since 1998 the rules have missed only those, ten days in all."""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache


def _easter(y: int) -> date:
    a, (b, c) = y % 19, divmod(y, 100)
    d, e = divmod(b, 4)
    h = (19 * a + b - d - (8 * b + 13) // 25 + 15) % 30
    i, k = divmod(c, 4)
    n = (32 + 2 * e + 2 * i - h - k) % 7
    month_day = h + n - 7 * ((a + 11 * h + 22 * n) // 451) + 114
    return date(y, month_day // 31, month_day % 31 + 1)


def _nth(y: int, month: int, weekday: int, n: int) -> date:
    first = date(y, month, 1)
    return first + timedelta((weekday - first.weekday()) % 7 + 7 * (n - 1))


@lru_cache
def holidays(year: int) -> frozenset[date]:
    may_31 = date(year, 5, 31)
    out = {_nth(year, 1, 0, 3), _nth(year, 2, 0, 3), _easter(year) - timedelta(2),
           may_31 - timedelta(may_31.weekday()), _nth(year, 9, 0, 1), _nth(year, 11, 3, 4)}
    fixed = [date(year, 1, 1), date(year, 7, 4), date(year, 12, 25)]
    if year >= 2022:
        fixed.append(date(year, 6, 19))
    for day in fixed:
        if day.weekday() == 6:
            out.add(day + timedelta(1))
        elif day.weekday() == 5:
            if day.month != 1:                       # a New Year's Day on a Saturday is not made up
                out.add(day - timedelta(1))
        else:
            out.add(day)
    return frozenset(out)


def is_session(day: date) -> bool:
    return day.weekday() < 5 and day not in holidays(day.year)


def sessions_left_in_month(day: date) -> int:
    """Sessions after `day` in the same month: 0 on the month's last session."""
    left, nxt = 0, day + timedelta(1)
    while nxt.month == day.month:
        left += is_session(nxt)
        nxt += timedelta(1)
    return left
