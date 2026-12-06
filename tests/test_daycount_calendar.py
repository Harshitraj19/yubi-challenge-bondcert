"""Day counts, grid and calendar: exact known values, including the SEBI leap-year rule."""

from datetime import date
from fractions import Fraction

import pytest

from bondcert.calendar import build_calendar
from bondcert.daycount import DayCount, Grid, add_months, year_fraction
from bondcert.errors import ValidationError


def grid(maturity=date(2030, 1, 15), freq=2, eom=False):
    return Grid(maturity, freq, eom)


def test_thirty_360_us_known_values():
    g = grid()
    # standard 30/360 bond-basis examples
    assert year_fraction(DayCount.THIRTY_360_US, date(2025, 1, 31), date(2025, 3, 31), g) == Fraction(60, 360)
    assert year_fraction(DayCount.THIRTY_360_US, date(2025, 1, 30), date(2025, 3, 31), g) == Fraction(60, 360)
    # end-of-February rule (NASD): Feb-28 (a non-leap month end) counts as day 30, so Feb-28 -> Mar-31 is 30 days
    assert year_fraction(DayCount.THIRTY_360_US, date(2025, 2, 28), date(2025, 3, 31), g) == Fraction(30, 360)
    assert year_fraction(DayCount.THIRTY_E_360, date(2025, 1, 31), date(2025, 3, 31), g) == Fraction(60, 360)
    assert year_fraction(DayCount.THIRTY_E_360, date(2025, 1, 15), date(2025, 7, 15), g) == Fraction(180, 360)


def test_actual_conventions():
    g = grid()
    assert year_fraction(DayCount.ACT_365F, date(2025, 1, 1), date(2026, 1, 1), g) == 1
    assert year_fraction(DayCount.ACT_360, date(2025, 1, 1), date(2025, 7, 1), g) == Fraction(181, 360)
    assert year_fraction(DayCount.ACT_365F, date(2024, 1, 1), date(2024, 1, 1), g) == 0


def test_icma_full_period_is_exactly_one_over_frequency():
    g = grid(date(2030, 1, 15), 2)
    for i in range(-10, 0):
        assert year_fraction(DayCount.ACT_ACT_ICMA, g.date(i), g.date(i + 1), g) == Fraction(1, 2)


def test_sebi_leap_year_uses_366_for_both_half_year_periods():
    """SEBI circular CIR/IMD/DF-1/122/2016, example 2: issue 1 Jan 2016, semi-annual, both 2016
    periods use 366 as the denominator (the second period contains no 29 Feb itself)."""
    g = Grid(date(2018, 1, 1), 2, False)
    first = year_fraction(DayCount.ACT_ACT_SEBI, date(2016, 1, 1), date(2016, 7, 1), g)
    second = year_fraction(DayCount.ACT_ACT_SEBI, date(2016, 7, 1), date(2017, 1, 1), g)
    assert first == Fraction(182, 366)
    assert second == Fraction(184, 366)
    # the following (non-leap) interest year uses 365
    third = year_fraction(DayCount.ACT_ACT_SEBI, date(2017, 1, 1), date(2017, 7, 1), g)
    assert third == Fraction(181, 365)


def test_sebi_quarterly_and_monthly_reckon_366_every_period_in_a_leap_interest_year():
    g = Grid(date(2018, 1, 1), 4, False)
    total = Fraction(0)
    for i in range(-8, -4):  # the four quarters of calendar 2016
        total += year_fraction(DayCount.ACT_ACT_SEBI, g.date(i), g.date(i + 1), g)
    assert total == Fraction(366, 366) == 1  # a leap interest year sums to exactly one year
    gm = Grid(date(2018, 1, 1), 12, False)
    assert sum(
        (year_fraction(DayCount.ACT_ACT_SEBI, gm.date(i), gm.date(i + 1), gm) for i in range(-24, -12)), Fraction(0)
    ) == 1


def test_sebi_full_years_sum_to_one_regardless_of_leap():
    g = Grid(date(2031, 3, 10), 2, False)
    for yr in range(2024, 2030):
        a, b = date(yr, 3, 10), date(yr + 1, 3, 10)
        assert year_fraction(DayCount.ACT_ACT_SEBI, a, b, g) == 1


def test_year_fraction_rejects_reversed_dates():
    with pytest.raises(ValidationError):
        year_fraction(DayCount.ACT_365F, date(2025, 2, 1), date(2025, 1, 1), grid())


def test_grid_month_end_handling():
    g = Grid(date(2030, 8, 31), 2, eom=False)
    assert g.date(-1) == date(2030, 2, 28)  # clipped, anchor day stays 31
    assert g.date(-2) == date(2029, 8, 31)
    g2 = Grid(date(2030, 8, 31), 2, eom=True)
    assert g2.date(-1) == date(2030, 2, 28)
    g3 = Grid(date(2028, 2, 29), 2, eom=True)
    assert g3.date(-1) == date(2027, 8, 31)  # end-of-month convention follows the month end


def test_grid_locate_is_consistent():
    g = grid(date(2033, 7, 31), 4)
    for d in [date(2025, 5, 1), date(2025, 10, 31), date(2030, 7, 30), date(2033, 7, 30)]:
        i = g.locate(d)
        assert g.date(i) <= d < g.date(i + 1)


def test_add_months_clips_to_month_length():
    assert add_months(date(2024, 1, 31), 1, 31, False) == date(2024, 2, 29)
    assert add_months(date(2024, 1, 31), 13, 31, False) == date(2025, 2, 28)


def test_calendar_roll_and_sebi_example():
    cal = build_calendar("WEEKENDS_ONLY")
    # SEBI example: 1 Jan 2017 is a Sunday -> next working day is 2 Jan 2017
    assert cal.following(date(2017, 1, 1)) == date(2017, 1, 2)
    assert cal.preceding(date(2017, 1, 1)) == date(2016, 12, 30)
    sample = build_calendar("IN_SAMPLE_FIXED")
    assert not sample.is_business_day(date(2026, 12, 25))
    assert sample.following(date(2026, 12, 25)) == date(2026, 12, 28)
    extra = build_calendar("WEEKENDS_ONLY", [date(2026, 3, 4)])
    assert not extra.is_business_day(date(2026, 3, 4))


def test_unknown_calendar_rejected():
    with pytest.raises(ValidationError):
        build_calendar("MARS")
