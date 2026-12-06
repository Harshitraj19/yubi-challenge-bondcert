"""SEBI conventions and schedule construction, checked against exact hand-computed values."""

from datetime import date
from fractions import Fraction

import pytest

from bondcert import service
from bondcert.errors import ScheduleError, ValidationError
from bondcert.schedule import build_schedule
from bondcert.terms import parse_terms
from helpers import request, terms


def sebi_bond(**kw):
    return terms(
        face_value="100000", issue_date="2016-01-01", maturity_date="2018-01-01",
        coupon={"type": "fixed", "rate_pct": "10"}, frequency=2,
        day_count="ACT_ACT_SEBI", business_day="SEBI", calendar="WEEKENDS_ONLY", **kw,
    )


def flows_by_sched(sched):
    return {(f.sched, f.kind): f for f in sched.flows}


def test_sebi_holiday_coupon_is_paid_next_day_but_amount_and_schedule_unchanged():
    s = build_schedule(parse_terms(sebi_bond()))
    f = flows_by_sched(s)
    jan = f[(date(2017, 1, 1), "coupon")]  # Sunday
    assert jan.pay == date(2017, 1, 2)
    # accrual ran to 31 Dec 2016 only: 184 days of the leap interest year (denominator 366)
    assert jan.amount == Fraction(100000) * Fraction(10, 100) * Fraction(184, 366)
    jul = f[(date(2017, 7, 1), "coupon")]  # Saturday -> Monday
    assert jul.pay == date(2017, 7, 3)
    assert jul.amount == Fraction(100000) * Fraction(10, 100) * Fraction(181, 365)  # non-leap year


def test_sebi_redemption_on_holiday_is_paid_on_previous_working_day():
    t = terms(face_value="100", issue_date="2015-12-31", maturity_date="2017-12-31",
              coupon={"type": "fixed", "rate_pct": "9"}, frequency=2, day_count="ACT_ACT_SEBI",
              business_day="SEBI", calendar="WEEKENDS_ONLY")
    s = build_schedule(parse_terms(t))
    last = [f for f in s.flows if f.sched == date(2017, 12, 31)]
    assert {f.kind for f in last} == {"coupon", "principal"}
    assert all(f.pay == date(2017, 12, 29) for f in last)  # Sunday -> Friday, interest included


def test_accrued_interest_follows_the_scheduled_not_the_shifted_date():
    s = build_schedule(parse_terms(sebi_bond()))
    # Friday 30 Dec 2016: coupon (sched 1 Jan, paid 2 Jan) still live; 182 days accrued of 366
    c = s.context(date(2016, 12, 30))
    assert any(f.sched == date(2017, 1, 1) for f in c.live)
    assert c.accrued == Fraction(100000) * Fraction(10, 100) * Fraction(182, 366)
    # Monday 2 Jan 2017: coupon paid today -> excluded; 1 day of the new period accrued
    c = s.context(date(2017, 1, 2))
    assert all(f.sched != date(2017, 1, 1) for f in c.live)
    assert c.accrued == Fraction(100000) * Fraction(10, 100) * Fraction(1, 365)


def test_settlement_between_scheduled_and_payment_date_warns():
    s = build_schedule(parse_terms(sebi_bond()))
    # 1 Jan 2017 is a Sunday: settling on the scheduled date itself lies inside the shift window
    c = s.context(date(2017, 1, 1))
    assert any("between the scheduled date" in w for w in c.warnings)
    assert all(e >= 0 for e in c.live_e)


def test_ex_coupon_window_gives_negative_accrued_and_drops_the_coupon():
    t = terms(face_value="100000", issue_date="2025-01-15", maturity_date="2030-01-15",
              coupon={"type": "fixed", "rate_pct": "9"}, frequency=2, day_count="ACT_ACT_SEBI",
              business_day="SEBI", calendar="IN_SAMPLE_FIXED", ex_coupon_days=15)
    s = build_schedule(parse_terms(t))
    before = s.context(date(2026, 12, 30))  # one day before the 15-day record-date window opens
    inside = s.context(date(2026, 12, 31))
    assert not before.in_ex and before.accrued > 0
    assert inside.in_ex and inside.accrued < 0
    assert len(inside.live) == len(before.live) - 1
    # accrued is minus the interest of the 15 remaining days of the period
    assert inside.accrued == -Fraction(100000) * Fraction(9, 100) * Fraction(15, 365)


def test_ex_coupon_dirty_price_drops_by_about_the_coupon():
    kw = dict(face_value="100000", issue_date="2025-01-15", maturity_date="2030-01-15",
              coupon={"type": "fixed", "rate_pct": "9"}, frequency=2, day_count="ACT_ACT_SEBI",
              business_day="SEBI", calendar="IN_SAMPLE_FIXED", ex_coupon_days=15)
    a = service.price({"terms": terms(**kw), "settlement": "2026-12-30", "yield_pct": "9"})
    b = service.price({"terms": terms(**kw), "settlement": "2026-12-31", "yield_pct": "9"})
    drop = float(a["prices"]["dirty_amount"]) - float(b["prices"]["dirty_amount"])
    assert drop == pytest.approx(4500, rel=0.01)  # roughly one semi-annual coupon
    # the CLEAN price moves smoothly across the ex-date
    assert abs(float(a["prices"]["clean_per100"]) - float(b["prices"]["clean_per100"])) < 0.05


def test_zero_coupon_has_single_flow_and_no_accrued():
    s = build_schedule(parse_terms(terms(coupon={"type": "zero"}, frequency=1)))
    assert len(s.flows) == 1 and s.flows[0].kind == "principal"
    assert s.context(date(2026, 3, 20)).accrued == 0


def test_amortising_schedule_conserves_principal_and_reduces_interest():
    t = terms(face_value="1000", issue_date="2025-01-15", maturity_date="2029-01-15",
              coupon={"type": "fixed", "rate_pct": "12"}, frequency=2, day_count="THIRTY_360_US",
              amortization=[{"date": "2027-01-15", "pct_of_face": "30"}, {"date": "2028-01-15", "pct_of_face": "20"}])
    s = build_schedule(parse_terms(t))
    principal = sum(f.amount for f in s.flows if f.kind == "principal")
    assert principal == 1000  # 300 + 200 + 500 at maturity
    coupons = [f.amount for f in s.flows if f.kind == "coupon"]
    assert coupons[0] == 60 and coupons[3] == 60  # full outstanding up to and including 2027-01-15
    assert coupons[4] == 42  # 70 % outstanding afterwards
    assert coupons[6] == 30  # 50 % outstanding in the last year


def test_step_up_rate_applies_from_period_start():
    t = terms(face_value="1000", issue_date="2025-01-15", maturity_date="2028-01-15", frequency=2,
              coupon={"type": "step_up", "steps": [{"from": "2025-01-15", "rate_pct": "8"},
                                                   {"from": "2026-01-15", "rate_pct": "10"}]})
    s = build_schedule(parse_terms(t))
    amounts = [f.amount for f in s.flows if f.kind == "coupon"]
    assert amounts[:2] == [40, 40] and amounts[2:] == [50, 50, 50, 50]


def test_short_and_long_first_coupon():
    base = dict(face_value="1000", maturity_date="2030-07-31", coupon={"type": "fixed", "rate_pct": "10"},
                frequency=2, day_count="ACT_ACT_ICMA", eom=True)
    short = build_schedule(parse_terms(terms(issue_date="2026-05-10", **base)))
    long_ = build_schedule(parse_terms(terms(issue_date="2026-01-10", first_coupon_date="2026-07-31", **base)))
    regular = Fraction(50)
    first_short = next(f.amount for f in short.flows if f.kind == "coupon")
    first_long = next(f.amount for f in long_.flows if f.kind == "coupon")
    assert first_short < regular < first_long
    assert first_short == regular * Fraction(82, 181)  # 10 May -> 31 Jul = 82 of 181 days (31 Jan -> 31 Jul)


def test_first_coupon_must_lie_on_the_grid():
    with pytest.raises(ScheduleError):
        build_schedule(parse_terms(terms(issue_date="2026-01-10", maturity_date="2030-07-31",
                                         first_coupon_date="2026-08-01", frequency=2)))


def test_amortisation_off_grid_rejected():
    with pytest.raises(ScheduleError):
        build_schedule(parse_terms(terms(amortization=[{"date": "2027-01-16", "pct_of_face": "10"}])))


def test_strict_settlement_on_weekend_is_rejected_with_next_business_day():
    req = request("2026-03-21")  # Saturday
    with pytest.raises(ValidationError) as ei:
        service.price(req)
    assert ei.value.details["next_business_day"] == "2026-03-23"
    out = service.price({**req, "settlement_policy": "roll_following"})
    assert out["settlement"] == "2026-03-23"
    assert any("rolled forward" in w for w in out["certificate"]["warnings"])


def test_call_dates_must_be_coupon_dates():
    req = request("2026-03-20", calls=[{"date": "2028-02-02", "price_pct": "102"}])
    with pytest.raises(ScheduleError):
        service.price(req)


def test_callable_price_to_worst_and_yield_to_worst():
    req = {"terms": terms(calls=[{"date": "2028-01-15", "price_pct": "100"}], coupon={"type": "fixed", "rate_pct": "12"}),
           "settlement": "2026-03-20", "price": {"clean_per100": "108"}}
    out = service.solve(req)
    ytm = float(out["scenarios"][0]["yield_pct"])
    ytc = float(next(s for s in out["scenarios"] if s["scenario"] == "call")["yield_pct"])
    assert ytc < ytm  # a premium bond called at par yields less than to maturity
    assert float(out["yield_to_worst_pct"]) == pytest.approx(ytc)


def test_settlement_after_maturity_payment_is_rejected():
    with pytest.raises(ScheduleError):
        service.price(request("2034-01-16"))
    with pytest.raises(ValidationError):
        service.price(request("2020-01-15"))  # before issue
