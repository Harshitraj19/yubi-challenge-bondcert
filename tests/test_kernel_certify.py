"""Pricing kernel and certified rounding."""

import math
import random
from datetime import date
from fractions import Fraction

import numpy as np
import pytest

from bondcert import service
from bondcert.certify import Quantity, round_half_up
from bondcert.kernel import dirty_quantity, exact_dirty, float_error_factor, price_float, price_float_matrix
from bondcert.oracle import oracle_dirty
from bondcert.schedule import get_schedule
from bondcert.terms import parse_terms, parse_yield_pct
from helpers import excel_price, request


def ctx_for(settle="2026-03-20", **kw):
    prep = service.prepare(request(settle, **kw))
    return prep


@pytest.mark.parametrize("settle", ["2026-03-20", "2026-01-16", "2026-07-14", "2027-11-02"])
@pytest.mark.parametrize("yld", ["3.5", "9", "14.25"])
def test_matches_excel_price_30_360(settle, yld):
    prep = service.prepare(request(settle, yld))
    q = dirty_quantity(prep.ctx, prep.y, prep.m)
    clean, dirty = excel_price(date.fromisoformat(settle), date(2034, 1, 15), 0.08, float(yld) / 100, 100, 2, "30/360")
    assert q.c == pytest.approx(dirty, rel=1e-12)
    assert q.shift(-prep.ctx.accrued).c == pytest.approx(clean, rel=1e-12)


@pytest.mark.parametrize("settle", ["2026-03-20", "2026-08-03", "2028-12-29"])
def test_matches_excel_price_act_act(settle):
    prep = service.prepare(request(settle, "7.7", day_count="ACT_ACT_ICMA"))
    q = dirty_quantity(prep.ctx, prep.y, prep.m)
    clean, dirty = excel_price(date.fromisoformat(settle), date(2034, 1, 15), 0.08, 0.077, 100, 2, "ACT/ACT")
    assert q.c == pytest.approx(dirty, rel=1e-12)
    assert q.shift(-prep.ctx.accrued).c == pytest.approx(clean, rel=1e-12)


def test_zero_yield_price_is_exactly_the_sum_of_cash_flows():
    prep = service.prepare(request("2026-03-20", "0"))
    assert exact_dirty(prep.ctx, prep.y, prep.m) == sum(f.amount for f in prep.ctx.live)
    assert dirty_quantity(prep.ctx, prep.y, prep.m).certify(4).tier == "EXACT"


def test_settlement_on_coupon_date_with_matching_compounding_is_exact_rational():
    prep = service.prepare(request("2026-07-15", "9"))
    assert prep.ctx.frac == 0
    q = dirty_quantity(prep.ctx, prep.y, prep.m)
    assert q.exact is not None
    assert q.certify(8).tier == "EXACT"


def test_exact_rational_ties_round_half_up():
    assert Quantity.from_exact(Fraction(1, 200)).certify(2).units == 1  # 0.005 -> 0.01
    assert Quantity.from_exact(Fraction(3, 200)).certify(2).units == 2  # 0.015 -> 0.02
    assert round_half_up(Fraction(-1, 200), 2) == -1  # away from zero


def test_float_bound_always_bounds_true_error():
    """Random cash-flow vectors vs the 80-digit oracle formula; worst ratio must stay below 1."""
    rng = random.Random(7)
    from mpmath import mp

    mp.dps = 60
    worst = 0.0
    for _ in range(4000):
        n = rng.randint(1, 120)
        cf = np.array([rng.uniform(0.1, 1e6) for _ in range(n)])
        e = np.sort(np.array([rng.uniform(0, 400) for _ in range(n)]))
        y = rng.uniform(-0.4, 2.0)
        m = rng.choice([1, 2, 4, 12])
        L = (m / 2) * math.log1p(y / m)
        c, b = price_float(cf, e, L)
        # y/L are floats here so the oracle uses the same float inputs: compare against exp(-e*L) in mp
        true2 = sum(mp.mpf(float(cf[i])) * mp.exp(-mp.mpf(float(e[i])) * mp.mpf(L)) for i in range(n))
        err2 = float(abs(mp.mpf(c) - true2))
        worst = max(worst, err2 / b if b else 0.0)
        assert err2 <= b
    assert worst < 1.0


def test_matrix_path_agrees_with_scalar_path_and_scalar_bound_is_tighter():
    """Batch (pairwise np.sum, n-term bound) and single (fsum, 1-term bound) price the same value;
    the correctly rounded fsum path must never carry a looser bound than the batch path."""
    rng = np.random.default_rng(3)
    cf = rng.uniform(1, 100, size=(50, 40))
    e = np.sort(rng.uniform(0, 30, size=(50, 40)), axis=1)
    L = rng.uniform(0.001, 0.2, size=50)
    pm, bm = price_float_matrix(cf, e, L)
    for i in range(50):
        p, b = price_float(cf[i], e[i], float(L[i]))
        assert abs(p - pm[i]) <= b + bm[i]  # both enclose the same true value
        assert 0 < b < bm[i]


def test_matrix_bound_also_holds_against_high_precision_reference():
    from mpmath import mp

    mp.dps = 60
    rng = np.random.default_rng(11)
    cf = rng.uniform(0.1, 1e6, size=(200, 120))
    e = np.sort(rng.uniform(0, 400, size=(200, 120)), axis=1)
    L = rng.uniform(-0.2, 0.9, size=200)
    pm, bm = price_float_matrix(cf, e, L)
    for i in range(200):
        true = mp.fsum(mp.mpf(float(cf[i, k])) * mp.exp(-mp.mpf(float(e[i, k])) * mp.mpf(float(L[i])))
                       for k in range(120))
        assert float(abs(mp.mpf(float(pm[i])) - true)) <= bm[i]


def test_underflowing_terms_disable_the_float_proof():
    """A term in the subnormal range has no relative-error guarantee: the bound must become infinite
    so that certification escalates to interval arithmetic instead of proving from a broken bound."""
    cf = np.array([1e-150, 1.0])
    e = np.array([300.0, 0.0])
    _, b = price_float(cf, e, 1.0)  # 1e-150 * exp(-300) ~ 5e-281: below the guard
    assert b == float("inf")
    _, bm = price_float_matrix(cf[None, :], e[None, :], np.array([1.0]))
    assert bm[0] == float("inf")


def test_certify_escalates_to_interval_and_matches_oracle():
    """With 10 decimal places the float bound straddles boundaries; the interval tier must decide."""
    tiers = set()
    for settle, yld in [("2026-03-20", "9.1234567"), ("2027-02-11", "6.25"), ("2028-09-29", "11.777")]:
        req = {**request(settle, yld, face_value="1000000"), "dp_amount": 10, "dp_per100": 10}
        out = service.price(req, verify=True)
        tiers.add(out["certificate"]["tier"])
        assert out["certificate"]["oracle"]["status"] == "AGREE"
    assert "INTERVAL" in tiers


def test_certify_fails_closed_when_intervals_cannot_decide():
    straddle = lambda bits: (Fraction(49, 100) / 100, Fraction(51, 100) / 100)  # noqa: E731  # contains 0.005
    q = Quantity(0.005, 1e-3, straddle, None)
    r = q.certify(2)
    assert r.tier == "UNRESOLVED"


def test_interval_precision_escalates_until_decided():
    calls = []

    def fn(bits):
        calls.append(bits)
        eps = Fraction(1, 2**bits)
        centre = Fraction(1, 200) + Fraction(1, 10**9)  # just above the 0.005 boundary
        return centre - eps, centre + eps

    r = Quantity(0.005, 1e-3, fn, None).certify(2)
    assert r.tier == "INTERVAL" and r.units == 1
    assert calls == sorted(calls) and calls[0] == 64


def test_extreme_inputs_stay_finite_and_certified():
    # 100-year monthly bond at 500 % yield; and 1-day-to-maturity bond; and negative yield
    req = request("2026-03-20", "500", issue_date="2026-01-15", maturity_date="2126-01-15", frequency=12,
                  day_count="ACT_365F")
    out = service.price(req, verify=True)
    assert out["certificate"]["oracle"]["status"] == "AGREE"
    assert float(out["prices"]["dirty_per100"]) > 0
    near = request("2034-01-13", "9")
    out = service.price(near, verify=True)
    assert out["certificate"]["oracle"]["status"] == "AGREE"
    neg = request("2026-03-20", "-5")
    out = service.price(neg, verify=True)
    assert float(out["prices"]["dirty_per100"]) > 100


def test_oracle_agrees_for_all_compounding_conventions():
    for comp in ("periodic", 1, 2, 4, 12):
        out = service.price({**request("2026-04-02", "8.4"), "compounding": comp}, verify=True)
        assert out["certificate"]["oracle"]["status"] == "AGREE"


def test_float_error_factor_monotone_in_size():
    assert float_error_factor(10, 5) < float_error_factor(500, 5) < float_error_factor(500, 500)


def test_exact_and_float_paths_agree():
    prep = service.prepare(request("2026-07-15", "9"))
    exact = exact_dirty(prep.ctx, prep.y, prep.m)
    mp_val = oracle_dirty(prep.ctx, prep.y, prep.m)
    assert abs(float(mp_val) - float(exact)) < 1e-9
    terms = parse_terms(request()["terms"])
    sched = get_schedule(terms)
    ctx = sched.context(date(2026, 7, 15))
    c, b = price_float(ctx.cf_float, ctx.e_float, (2 / 2) * math.log1p(0.045))
    assert abs(c - float(exact)) <= b
    assert parse_yield_pct("9") == Fraction(9, 100)


def test_fixed_point_enclosure_contains_the_true_value_and_tightens_with_precision():
    """The interval tier's integer fixed-point enclosure must contain the true price for every
    request (both the exp(frac L) * exp(-L)**n recurrence and the direct per-flow fallback, positive
    and negative yields) and must narrow as precision grows. The reference is 200 digits: the
    80-digit oracle is itself too coarse to judge a 256-bit (~77 digit) enclosure."""
    import dataclasses

    from mpmath import mp, mpf

    from bondcert.audit import random_request
    from bondcert.errors import BondCertError
    from bondcert.kernel import interval_fn

    def reference(c, y, m):  # direct power formula, 200 digits
        mp.dps = 200
        base = 1 + mpf(y.numerator) / y.denominator / m
        return mp.fsum(mpf(cf.numerator) / cf.denominator * mp.power(base, -mpf(m * e.numerator) / (c.frequency * e.denominator))
                       for cf, e in zip(c.cf_exact, c.e_exact, strict=True))

    rng = random.Random(2026)
    checked = 0
    while checked < 80:
        try:
            prep = service.prepare(random_request(rng))
        except BondCertError:
            continue
        ctx = prep.ctx
        variants = [ctx]
        if any(ctx.e_exact):  # force the direct path: move exponents off the n - frac lattice
            variants.append(dataclasses.replace(ctx, e_exact=tuple(e + Fraction(1, 7) if e else e for e in ctx.e_exact)))
        for c in variants:
            truth = reference(c, prep.y, prep.m)
            fn = interval_fn(c, prep.y, prep.m)
            (lo64, hi64), (lo256, hi256) = fn(64), fn(256)
            for lo, hi in ((lo64, hi64), (lo256, hi256)):
                assert mpf(lo.numerator) / lo.denominator <= truth <= mpf(hi.numerator) / hi.denominator
            assert hi256 - lo256 < hi64 - lo64 or hi64 == lo64
        checked += 1
