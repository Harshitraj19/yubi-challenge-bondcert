"""Property-based invariants (Hypothesis) over randomly generated, structurally diverse bonds.

Each example is a seeded `random_request`, so every failure is reproducible from one integer.
Profiles: HYPOTHESIS_PROFILE=ci (60 examples) | default (150) | thorough (1500).
"""

import math
import random
from datetime import date
from fractions import Fraction

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from bondcert import service
from bondcert.audit import random_request
from bondcert.errors import BondCertError
from bondcert.kernel import dirty_quantity, log_discount_per_period, price_float
from bondcert.risk import risk_metrics

seeds = st.integers(min_value=0, max_value=2**32 - 1)


def prepared(seed):
    req = random_request(random.Random(seed))
    req["dp_amount"], req["dp_per100"] = 2, 4
    try:
        return req, service.prepare(req)
    except BondCertError:
        assume(False)


def price_at(prep, y):
    big_l = log_discount_per_period(y, prep.m, prep.ctx.frequency)
    return price_float(prep.ctx.cf_float, prep.ctx.e_float, big_l)


@given(seeds)
def test_clean_plus_accrued_equals_dirty_within_one_rounding_unit(seed):
    req, _ = prepared(seed)
    out = service.price(req)
    p = out["prices"]
    for dp, keys in ((2, ("clean_amount", "accrued_amount", "dirty_amount")),
                     (4, ("clean_per100", "accrued_per100", "dirty_per100"))):
        scale = 10**dp
        clean, acc, dirty = (round(float(p[k]) * scale) for k in keys)
        assert abs(clean + acc - dirty) <= 1


@given(seeds)
def test_price_strictly_decreases_with_yield(seed):
    _, prep = prepared(seed)
    y = prep.y
    assume(y + Fraction(1, 10000) < 5 and y - Fraction(1, 10000) > Fraction(-1, 2))
    (p_lo, b_lo), (p0, b0), (p_hi, b_hi) = (price_at(prep, y - Fraction(1, 10000)), price_at(prep, y),
                                            price_at(prep, y + Fraction(1, 10000)))
    assume(p0 > 1e-9 and prep.ctx.e_float.max() > 0.01)
    assert p_lo - b_lo > p0 + b0 > 0 and p0 - b0 > p_hi + b_hi


@given(seeds)
def test_present_values_sum_to_dirty_price(seed):
    req, prep = prepared(seed)
    out = service.price(req)
    total = sum(f["pv_float"] for f in out["cashflows"])
    dirty = float(out["prices"]["dirty_amount"])
    assert total == pytest.approx(dirty, rel=1e-9, abs=0.0051)


@given(seeds)
def test_convexity_positive_and_duration_bounded_by_maturity(seed):
    _, prep = prepared(seed)
    r = risk_metrics(prep.ctx, prep.y, prep.m)
    assert r["convexity"] > 0
    assert 0 <= r["macaulay_duration_years"] <= prep.ctx.e_float.max() / prep.ctx.frequency + 1e-9
    assert r["modified_duration"] <= r["macaulay_duration_years"] + 1e-12 or prep.y < 0


@given(seeds)
def test_risk_metrics_match_central_finite_differences(seed):
    _, prep = prepared(seed)
    y = float(prep.y)
    assume(-0.3 < y < 1.5)
    r = risk_metrics(prep.ctx, prep.y, prep.m)
    h = 1e-5
    p_m, _ = price_at(prep, Fraction(y - h))
    p_p, _ = price_at(prep, Fraction(y + h))
    p0, _ = price_at(prep, prep.y)
    assume(p0 > 1e-6)
    d_fd = -(p_p - p_m) / (2 * h * p0)
    assert r["modified_duration"] == pytest.approx(d_fd, rel=2e-5, abs=2e-6)
    h2 = 1e-3
    q_m, _ = price_at(prep, Fraction(y - h2))
    q_p, _ = price_at(prep, Fraction(y + h2))
    c_fd = (q_p + q_m - 2 * p0) / (h2**2 * p0)
    assert r["convexity"] == pytest.approx(c_fd, rel=2e-3, abs=2e-3)


@given(seeds)
def test_yield_round_trip_reprices_to_target(seed):
    from bondcert.solver import solve_yield

    _, prep = prepared(seed)
    p0, _ = price_at(prep, prep.y)
    assume(p0 > 1e-6 and prep.ctx.e_float.max() > 0.05)
    assume(-0.45 < float(prep.y) < 4.5)
    res = solve_yield(prep.ctx, p0, prep.m)
    p1, b1 = price_at(prep, Fraction(res.y))
    assert abs(p1 - p0) <= 1e-9 * p0 + b1
    assert res.lo <= res.y <= res.hi


@given(seeds)
def test_certificate_is_deterministic_and_thread_safe(seed):
    from concurrent.futures import ThreadPoolExecutor

    req, _ = prepared(seed)
    first = service.price(req)["certificate"]["certificate_id"]
    with ThreadPoolExecutor(max_workers=4) as ex:
        ids = list(ex.map(lambda _: service.price(req)["certificate"]["certificate_id"], range(8)))
    assert set(ids) == {first}


@given(seeds)
def test_dirty_price_bounded_by_undiscounted_cash_flows(seed):
    _, prep = prepared(seed)
    total = float(sum(prep.ctx.cf_exact))
    q = dirty_quantity(prep.ctx, prep.y, prep.m)
    tol = 1e-9 * total + q.b
    if prep.y >= 0:
        assert q.c <= total + tol
    else:
        assert q.c >= total - tol


@given(seeds)
def test_certified_result_agrees_with_independent_oracle(seed):
    req, _ = prepared(seed)
    out = service.price(req, verify=True)
    assert out["certificate"]["oracle"]["status"] in ("AGREE", "INCONCLUSIVE")


# Anchor days stop at 27: under 30/360 US a period that starts or ends on the last day of February is
# 28/360 or 29/360 long, so its coupon is legitimately smaller than a "regular" one and a par bond is
# not exactly par. That is the convention working as defined (docs/DECISIONS.md ADR-6), not a defect;
# test_30_360_february_end_coupon_is_shorter below pins the amount.
@given(st.integers(2, 15), st.sampled_from([1, 2, 4, 12]), st.integers(1, 27), st.integers(1, 12),
       st.integers(0, 2500), st.sampled_from(["THIRTY_360_US", "ACT_ACT_ICMA", "THIRTY_E_360"]),
       st.integers(0, 29))
def test_par_bond_prices_at_exactly_par_on_a_coupon_date(years, freq, day, month, rate_bp, dc, k_raw):
    """y = coupon rate, compounding = frequency, settlement on a coupon date: price is EXACTLY 100."""
    from bondcert.daycount import add_months

    maturity = date(2040, month, day)
    issue = add_months(maturity, -12 * years, day, False)
    n = years * freq
    k = k_raw % (n - 1)  # which coupon date to settle on (0 = first coupon date; never maturity)
    settle = add_months(maturity, -(12 // freq) * (n - 1 - k), day, False)
    rate = f"{rate_bp / 100:.2f}"
    req = {"terms": {"face_value": "100", "issue_date": issue.isoformat(), "maturity_date": maturity.isoformat(),
                     "coupon": {"type": "fixed", "rate_pct": rate}, "frequency": freq, "day_count": dc,
                     "business_day": "NONE", "calendar": "WEEKENDS_ONLY"},
           "settlement": settle.isoformat(), "yield_pct": rate, "settlement_policy": "roll_following"}
    assume(settle < maturity and settle.weekday() < 5)  # the property is about coupon dates, not weekend rolls
    out = service.price(req)
    assert out["prices"]["dirty_per100"] == "100.0000"
    assert out["certificate"]["tier"] == "EXACT"
    assert out["prices"]["accrued_per100"] == "0.0000"


def test_price_increases_with_coupon_rate():
    base = {"terms": {"face_value": "100", "issue_date": "2024-01-15", "maturity_date": "2034-01-15",
                      "coupon": {"type": "fixed", "rate_pct": "7"}, "frequency": 2, "day_count": "ACT_ACT_ICMA",
                      "business_day": "NONE"}, "settlement": "2026-03-20", "yield_pct": "9"}
    prices = []
    for rate in ("5", "7", "9", "11"):
        req = {**base, "terms": {**base["terms"], "coupon": {"type": "fixed", "rate_pct": rate}}}
        prices.append(float(service.price(req)["prices"]["dirty_per100"]))
    assert prices == sorted(prices) and len(set(prices)) == 4


def test_zero_coupon_closed_form():
    req = {"terms": {"face_value": "1000", "issue_date": "2024-01-15", "maturity_date": "2029-01-15",
                     "coupon": {"type": "zero"}, "frequency": 1, "day_count": "ACT_365F", "business_day": "NONE"},
           "settlement": "2026-01-15", "yield_pct": "8"}
    out = service.price({**req, "dp_amount": 6})
    assert float(out["prices"]["dirty_amount"]) == pytest.approx(1000 / 1.08**3, abs=1e-6)
    assert math.isclose(out["risk"]["macaulay_duration_years"], 3.0, rel_tol=1e-12)


def test_30_360_february_end_coupon_is_shorter():
    """30/360 US: 2039-02-28 (last day of Feb) -> 2040-02-28 (not the last day, leap year) is 358 days,
    so the annual coupon on 100 at 6% is 6 * 358/360 = 5.9667, not 6. This is the convention, and it
    is what makes par bonds on February-end anchors price a hair under par."""
    req = {"terms": {"face_value": "100", "issue_date": "2038-02-28", "maturity_date": "2040-02-28",
                     "coupon": {"type": "fixed", "rate_pct": "6"}, "frequency": 1, "day_count": "THIRTY_360_US",
                     "business_day": "NONE", "calendar": "WEEKENDS_ONLY"},
           "settlement": "2039-02-28", "yield_pct": "6", "dp_amount": 8, "dp_per100": 10}
    out = service.price(req)
    coupon = [c for c in out["cashflows"] if c["kind"] == "coupon"][0]
    assert abs(coupon["amount_float"] - 6 * 358 / 360) < 1e-9
    assert float(out["prices"]["dirty_per100"]) < 100
