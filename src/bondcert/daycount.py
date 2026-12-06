"""Coupon-period grid and day-count conventions.

All year fractions are exact ``Fraction`` values: no floating point enters the schedule.

Grid
----
A ``Grid`` is the notional regular coupon grid anchored at the maturity date and extended
backwards (index 0 = maturity, -1 = one period earlier, ...). Coupon dates, the issue stub, and
the period-position of any settlement date are all defined against this grid, which is what makes
odd (short or long) first coupons well defined.

Conventions
-----------
``ACT_365F``, ``ACT_360``, ``THIRTY_360_US`` (NASD bond basis, same as Excel basis 0),
``THIRTY_E_360``, ``ACT_ACT_ICMA`` (actual/actual by reference period), and ``ACT_ACT_SEBI``:
the SEBI convention for listed Indian debt securities (circular CIR/IMD/DF-1/122/2016):
actual days, with the denominator 366 for every coupon period that falls in a 12-month interest
year containing 29 February, otherwise 365 (so 366 is the denominator twice for half-yearly
coupons, four times for quarterly, ...).
"""

from __future__ import annotations

import calendar as _cal
from datetime import date
from enum import Enum
from fractions import Fraction

from .errors import ValidationError


class DayCount(str, Enum):
    ACT_365F = "ACT_365F"
    ACT_360 = "ACT_360"
    THIRTY_360_US = "THIRTY_360_US"
    THIRTY_E_360 = "THIRTY_E_360"
    ACT_ACT_ICMA = "ACT_ACT_ICMA"
    ACT_ACT_SEBI = "ACT_ACT_SEBI"


def _last_day(y: int, m: int) -> int:
    return _cal.monthrange(y, m)[1]


def _is_month_end(d: date) -> bool:
    return d.day == _last_day(d.year, d.month)


def add_months(base: date, months: int, anchor_day: int, eom: bool) -> date:
    total = base.year * 12 + (base.month - 1) + months
    year, m0 = divmod(total, 12)
    month = m0 + 1
    if not 1 <= year <= 9999:
        raise ValidationError("date arithmetic left the supported year range", year=year)
    last = _last_day(year, month)
    day = last if eom else min(anchor_day, last)
    return date(year, month, day)


_Date = date  # Grid has a method called `date`, which would shadow the type inside the class body


class Grid:
    """Regular coupon grid anchored at maturity (index 0), extending to negative indices."""

    def __init__(self, maturity: date, freq: int, eom: bool) -> None:
        if freq not in (1, 2, 4, 12):
            raise ValidationError("frequency must be one of 1, 2, 4, 12", field="frequency", value=freq)
        self.maturity = maturity
        self.freq = freq
        self.step = 12 // freq
        self.eom = bool(eom) and _is_month_end(maturity)
        self._cache: dict[int, date] = {}

    def date(self, i: int) -> date:
        got = self._cache.get(i)
        if got is None:
            got = add_months(self.maturity, i * self.step, self.maturity.day, self.eom)
            self._cache[i] = got
        return got

    def locate(self, d: _Date) -> int:
        """Largest index i with date(i) <= d."""
        months = (d.year - self.maturity.year) * 12 + (d.month - self.maturity.month)
        i = months // self.step
        while self.date(i) > d:
            i -= 1
        while self.date(i + 1) <= d:
            i += 1
        return int(i)


def _thirty_360_days(a: date, b: date, us: bool) -> int:
    d1, d2 = a.day, b.day
    if us:
        a_feb_end = a.month == 2 and _is_month_end(a)
        b_feb_end = b.month == 2 and _is_month_end(b)
        if a_feb_end and b_feb_end:
            d2 = 30
        if a_feb_end:
            d1 = 30
        if d2 == 31 and d1 >= 30:
            d2 = 30
        if d1 == 31:
            d1 = 30
    else:
        d1 = min(d1, 30)
        d2 = min(d2, 30)
    return 360 * (b.year - a.year) + 30 * (b.month - a.month) + (d2 - d1)


def _has_leap_day(start: date, end: date) -> bool:
    """True if 29 February falls in [start, end)."""
    return any(_cal.isleap(y) and start <= date(y, 2, 29) < end for y in range(start.year, end.year + 1))


def _yf_icma(a: date, b: date, grid: Grid) -> Fraction:
    total = Fraction(0)
    cur = a
    i = grid.locate(cur)
    while cur < b:
        ps, pe = grid.date(i), grid.date(i + 1)
        seg_end = min(b, pe)
        total += Fraction((seg_end - cur).days, (pe - ps).days * grid.freq)
        cur = seg_end
        i += 1
    return total


def _yf_sebi(a: date, b: date, grid: Grid) -> Fraction:
    total = Fraction(0)
    cur = a
    block_start_idx = grid.freq * (grid.locate(cur) // grid.freq)
    while cur < b:
        block_start = grid.date(block_start_idx)
        block_end = grid.date(block_start_idx + grid.freq)
        seg_end = min(b, block_end)
        denom = 366 if _has_leap_day(block_start, block_end) else 365
        total += Fraction((seg_end - cur).days, denom)
        cur = seg_end
        block_start_idx += grid.freq
    return total


def year_fraction(dc: DayCount, a: date, b: date, grid: Grid) -> Fraction:
    """Exact year fraction between two dates under convention ``dc`` (a <= b)."""
    if b < a:
        raise ValidationError("year_fraction requires a <= b", a=a.isoformat(), b=b.isoformat())
    if a == b:
        return Fraction(0)
    if dc is DayCount.ACT_365F:
        return Fraction((b - a).days, 365)
    if dc is DayCount.ACT_360:
        return Fraction((b - a).days, 360)
    if dc is DayCount.THIRTY_360_US:
        return Fraction(_thirty_360_days(a, b, True), 360)
    if dc is DayCount.THIRTY_E_360:
        return Fraction(_thirty_360_days(a, b, False), 360)
    if dc is DayCount.ACT_ACT_ICMA:
        return _yf_icma(a, b, grid)
    if dc is DayCount.ACT_ACT_SEBI:
        return _yf_sebi(a, b, grid)
    raise ValidationError(f"unsupported day count {dc!r}")
