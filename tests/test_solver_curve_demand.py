"""Yield solver, curve bootstrap / Z-spread, and demand / elasticity."""

from fractions import Fraction

import numpy as np
import pytest

from bondcert import curve as cv
from bondcert import demand as dm
from bondcert import service
from bondcert.errors import SolverError, ValidationError
from bondcert.solver import solve_yield
from helpers import request, terms


def prep_for(yld="9.1", settle="2026-03-20", **kw):
    return service.prepare(request(settle, yld, **kw))


@pytest.mark.parametrize("yld", ["-3", "0", "0.5", "5", "9.1", "25", "180", "480"])
def test_solver_round_trip_and_certified_bracket(yld):
    prep = prep_for(yld)
    from bondcert.kernel import dirty_quantity

    target = dirty_quantity(prep.ctx, prep.y, prep.m).c
    res = solve_yield(prep.ctx, target, prep.m)
    assert res.y == pytest.approx(float(prep.y), abs=1e-9)
    assert res.lo <= float(prep.y) + 1e-9 and float(prep.y) - 1e-9 <= res.hi
    assert res.hi - res.lo < 1e-9


def test_unattainable_price_fails_closed():
    prep = prep_for()
    with pytest.raises(SolverError):
        solve_yield(prep.ctx, 1e-12, prep.m)  # would need a yield far above 500 %
    with pytest.raises(SolverError):
        solve_yield(prep.ctx, 1e12, prep.m)
    with pytest.raises(SolverError):
        solve_yield(prep.ctx, -5.0, prep.m)


def test_solve_from_clean_dirty_and_amount_inputs_agree():
    base = request("2026-03-20", "9.1")
    out = service.price(base)
    ys = []
    for spec in ({"clean_per100": out["prices"]["clean_per100"]}, {"dirty_per100": out["prices"]["dirty_per100"]},
                 {"clean_amount": out["prices"]["clean_amount"]}, {"dirty_amount": out["prices"]["dirty_amount"]}):
        solved = service.price({**base, "yield_pct": None, "price": spec})
        ys.append(float(solved["solved_yield"]["yield_pct"]))
    # inputs were rounded to 4 dp per 100 / 2 dp of a 100 face, i.e. up to 0.005 of price resolution
    assert max(ys) - min(ys) < 2e-3
    assert ys[0] == pytest.approx(9.1, abs=2e-4)
    assert ys[1] == pytest.approx(9.1, abs=2e-4)


def test_price_input_must_have_exactly_one_key():
    with pytest.raises(ValidationError):
        service.price({**request(), "yield_pct": None, "price": {"clean_per100": "99", "dirty_per100": "100"}})


# ------------------------------------------------------------------------------------ curve
def test_bootstrapped_curve_reprices_its_own_par_bonds_at_par():
    c = cv.sample_curve()
    # a semi-annual par bond maturing at 5y with the interpolated 5y par yield must price at 1
    par5 = 0.0670
    t = np.arange(1, 11) * 0.5
    price = np.sum(par5 / 2 * c.df(t)) + c.df(np.array([5.0]))[0]
    assert price == pytest.approx(1.0, abs=1e-12)


def test_curve_is_monotone_and_refuses_extrapolation():
    c = cv.sample_curve()
    assert np.all(np.diff(c.dfs) < 0)
    with pytest.raises(ValidationError):
        c.df(np.array([31.0]))


def test_bad_curve_inputs_rejected():
    for tenors, par in [([1], [5]), ([1, 2], [5]), ([2, 1], [5, 5]), ([1, 2], [5, 5]), ([0.5, 1], [5, float("nan")])]:
        with pytest.raises(ValidationError):
            cv.bootstrap_par_curve(tenors, par)


def test_zspread_roundtrip_and_zero_spread_on_curve_price():
    req = {**request("2026-03-20", None), "yield_pct": None}
    req["terms"] = terms()
    base = service.zspread({"terms": req["terms"], "settlement": "2026-03-20", "z_spread_bp": "0"})
    solved = service.zspread({"terms": req["terms"], "settlement": "2026-03-20",
                              "price": {"clean_per100": f"{base['clean_per100']:.10f}"}})
    assert abs(solved["z_spread_bp"]) < 1e-3
    wide = service.zspread({"terms": req["terms"], "settlement": "2026-03-20", "z_spread_bp": "150"})
    assert wide["dirty_per100"] < base["dirty_per100"]
    back = service.zspread({"terms": req["terms"], "settlement": "2026-03-20",
                            "price": {"clean_per100": f"{wide['clean_per100']:.10f}"}})
    assert back["z_spread_bp"] == pytest.approx(150, abs=1e-3)


def test_zspread_refuses_bond_beyond_curve():
    far = terms(issue_date="2026-01-15", maturity_date="2066-01-15")
    with pytest.raises(ValidationError):
        service.zspread({"terms": far, "settlement": "2026-03-20", "z_spread_bp": "0"})


# ------------------------------------------------------------------------------------ demand
def test_synthetic_book_is_deterministic():
    a = dm.synthetic_book(7, 300, 100.0)
    b = dm.synthetic_book(7, 300, 100.0)
    assert np.array_equal(a[0], b[0]) and np.array_equal(a[1], b[1])


def test_elasticity_negative_ci_contains_point_and_is_reproducible():
    p, q = dm.synthetic_book(3, 600, 100.0, 0.012)
    r1 = dm.analyze(p, q, float(q.sum()) * 0.5)
    r2 = dm.analyze(p, q, float(q.sum()) * 0.5)
    assert r1["elasticity_global"] < 0 and r1["elasticity_at_reference"] < 0
    lo, hi = r1["elasticity_global_ci95"]
    assert lo <= r1["elasticity_global"] <= hi
    lo, hi = r1["elasticity_at_reference_ci95"]
    assert lo <= r1["elasticity_at_reference"] <= hi
    assert r1["elasticity_global"] == r2["elasticity_global"]
    assert r1["elasticity_global_ci95"] == r2["elasticity_global_ci95"]


def test_demand_curve_is_non_increasing_and_cutoff_covers_issue():
    p, q = dm.synthetic_book(5, 500, 100.0)
    size = float(q.sum()) * 0.4
    r = dm.analyze(p, q, size)
    qs = r["demand_curve"]["quantity"]
    assert all(a >= b for a, b in zip(qs, qs[1:], strict=False))
    covered = float(q[p >= r["cutoff_price"]].sum())
    assert r["book_status"] == "COVERED" and covered >= size
    over = dm.analyze(p, q, float(q.sum()) * 5)
    assert over["book_status"] == "UNDERSUBSCRIBED"


def test_elasticity_recovers_a_known_constant_elasticity():
    """Bids drawn so that Q(P) ~ P**-8 exactly: the estimator must recover ~ -8."""
    rng = np.random.default_rng(1)
    u = rng.uniform(size=20000)
    prices = 90.0 * u ** (-1.0 / 8.0)  # Pareto tail => Q(P) proportional to P**-8
    qty = np.ones_like(prices)
    r = dm.analyze(prices, qty, 1000.0)
    assert r["elasticity_global"] == pytest.approx(-8.0, abs=0.6)


def test_demand_service_links_to_duration_and_cutoff_yield():
    bond = request("2026-03-20", "9")
    out = service.demand({"synthetic": {"seed": 9, "n": 300, "ref_price": 99.0}, "issue_size": 5e8, "bond": bond})
    link = out["duration_link"]
    eps = out["elasticity_at_reference"]
    assert link["demand_change_pct_per_bp_yield_rise"] == pytest.approx(-eps * link["modified_duration"] * 0.01)
    assert float(out["cutoff_yield_pct"]) > 0


def test_bad_bids_rejected():
    with pytest.raises(ValidationError):
        dm.parse_bids([{"price": 100, "qty": -1}] * 20)
    with pytest.raises(ValidationError):
        dm.parse_bids([{"price": 100}] * 20)
    with pytest.raises(ValidationError):
        dm.parse_bids([{"price": 100, "qty": 1}] * 3)
    assert Fraction(1) == 1
