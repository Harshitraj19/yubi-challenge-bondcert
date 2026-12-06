"""Regression tests for defects found in the review pass (see docs/AI_AUDIT_LOG.md, entries 6-13).

Each test reproduces the original failure (a crash, a silent wrong answer, or an unbounded cost)
and pins the fixed behaviour.
"""

import json
from datetime import date
from fractions import Fraction

import numpy as np
import pytest
from fastapi.testclient import TestClient

from bondcert import service
from bondcert.api import MAX_BODY_BYTES, app
from bondcert.cli import main
from bondcert.errors import BondCertError, ScheduleError, ValidationError
from bondcert.oracle import oracle_units
from bondcert.schedule import build_schedule, get_schedule
from bondcert.terms import parse_terms
from helpers import request, terms

client = TestClient(app, raise_server_exceptions=False)


# --------------------------------------------------------------------- oracle on exact rounding ties
def tie_request():
    # zero yield -> the price is the exact rational 100.125: a genuine HALF_UP tie at 2 dp
    return request(coupon={"type": "zero"}, frequency=1, redemption_pct="100.125", yield_pct="0") | {
        "dp_per100": 2, "dp_amount": 2}


def test_verify_on_exact_tie_agrees_instead_of_crashing():
    """Was: oracle_round returned None on a tie and oracle_units did int(None) -> HTTP 500."""
    r = client.post("/v1/price?verify=true", json=tie_request())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["prices"]["dirty_per100"] == "100.13"  # HALF_UP, away from zero
    assert body["certificate"]["tier"] == "EXACT"
    assert body["certificate"]["oracle"]["status"] == "AGREE"


def test_oracle_units_decides_ties_exactly_and_never_returns_garbage():
    prep = service.prepare(tie_request())
    assert oracle_units(prep.ctx, prep.y, prep.m, 2, scale=Fraction(100) / prep.ctx.face) == 10013
    assert oracle_units(prep.ctx, prep.y, prep.m, 2, shift=-Fraction(20025, 100)) == -10013  # -100.125 -> away from zero


# --------------------------------------------------------------------- non-finite / undefined outputs
def test_flat_order_book_is_a_typed_error_not_nan():
    r = client.post("/v1/demand", json={"bids": [{"price": 100, "qty": 1}] * 20})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_INPUT"


@pytest.mark.parametrize("bad", [True, None, "abc", "1e400", [1], -5])
def test_bid_fields_are_parsed_strictly(bad):
    bids = [{"price": 100 + k, "qty": 10} for k in range(20)]
    bids[3]["price"] = bad
    with pytest.raises(ValidationError):
        service.demand({"bids": bids})


@pytest.mark.parametrize("z", ["-1e20", "1e20", "-10001"])
def test_out_of_range_z_spread_is_rejected(z):
    """Was: exp(-z t) overflowed to inf and the JSON encoder raised -> HTTP 500."""
    r = client.post("/v1/zspread", json={**request(), "z_spread_bp": z})
    assert r.status_code == 422


# --------------------------------------------------------------------- HTTP error contract
def test_bad_query_parameters_and_unknown_routes_use_the_typed_error_shape():
    for resp in (client.get("/v1/audit?n=abc"), client.get("/v1/nope")):
        assert set(resp.json()) == {"error"} and {"code", "message", "details"} <= set(resp.json()["error"])


def test_body_cap_is_enforced_from_the_declared_length():
    big = b" " * (MAX_BODY_BYTES + 1)
    r = client.post("/v1/price", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 422 and "too large" in r.json()["error"]["message"]


# --------------------------------------------------------------------- term-sheet strictness
@pytest.mark.parametrize("eom", ["false", "true", 0, 1, None])
def test_eom_must_be_a_json_boolean(eom):
    """Was: bool("false") is True, silently switching on the end-of-month rule."""
    with pytest.raises(ValidationError):
        parse_terms(terms(eom=eom))


@pytest.mark.parametrize("when", ["2020-01-15", "2024-01-15", "2034-01-15", "2040-01-15"])
def test_option_dates_outside_the_bond_life_are_rejected(when):
    """Was: a call before issue was accepted and silently ignored."""
    with pytest.raises(ValidationError):
        parse_terms(terms(calls=[{"date": when, "price_pct": "100"}]))


def test_off_grid_option_date_fails_for_every_endpoint():
    """Was: only the code path that happened to price the option noticed the bad date."""
    t = parse_terms(terms(puts=[{"date": "2028-02-02", "price_pct": "100"}]))
    with pytest.raises(ScheduleError):
        build_schedule(t)
    req = request(puts=[{"date": "2028-02-02", "price_pct": "100"}])
    for fn in (service.price, service.timeline, service.price_yield_curve):
        with pytest.raises(ScheduleError):
            fn(req)


def test_sebi_interest_on_a_call_date_is_paid_with_the_redemption():
    # 2028-01-15 is a Saturday; SEBI pays redemption AND the interest due with it on the previous day
    t = parse_terms(terms(business_day="SEBI", calls=[{"date": "2028-01-15", "price_pct": "101"}]))
    s = build_schedule(t)
    on_call = [f for f in s.variant_flows(date(2028, 1, 15), Fraction(101, 100)) if f.sched == date(2028, 1, 15)]
    assert {f.kind for f in on_call} == {"coupon", "principal"}
    assert all(f.pay == date(2028, 1, 14) for f in on_call)


# --------------------------------------------------------------------- chart data
def test_timeline_record_dates_follow_the_term_sheet():
    """Was: record dates were drawn 15 days before every coupon even for bonds without a record date."""
    assert service.timeline(request())["record_dates"] == []
    out = service.timeline(request(ex_coupon_days=7))
    assert out["record_dates"][0] == "2024-07-08"  # 7 days before the 2024-07-15 coupon
    assert len(out["dates"]) == len(set(out["dates"]))


def test_price_yield_window_is_ascending_even_at_the_yield_limits():
    for y in ("500", "-50", "499.99"):
        ys = service.price_yield_curve(request(yield_pct=y))["yields_pct"]
        assert all(b > a for a, b in zip(ys, ys[1:], strict=False))


# --------------------------------------------------------------------- performance guarantees
def test_long_monthly_bond_with_large_face_stays_on_the_float_tier():
    """Was: the n-term summation bound (n ~ 360 flows) forced the slow interval tier on most requests."""
    # face 1e11 at 2 dp: the old bound was ~0.8 rounding units, so FLOAT was impossible; now ~0.07
    req = request(face_value="100000000000", issue_date="2025-01-15", maturity_date="2055-01-15",
                  frequency=12, settlement="2026-03-20", yield_pct="8.37")
    out = service.price(req, verify=True)
    assert out["certificate"]["tier"] == "FLOAT"
    assert out["certificate"]["oracle"]["status"] == "AGREE"


def test_settlement_context_is_cached_immutable_and_identical():
    t = parse_terms(terms())
    s = get_schedule(t)
    a, b = s.context(date(2026, 3, 20)), s.context(date(2026, 3, 20))
    assert a is b
    with pytest.raises(ValueError):
        a.cf_float[0] = 0.0  # shared through the cache: must be read-only
    fresh = build_schedule(t).context(date(2026, 3, 20))
    assert fresh.cf_exact == a.cf_exact and fresh.e_exact == a.e_exact and fresh.accrued == a.accrued
    assert np.array_equal(fresh.cf_float, a.cf_float)


def test_batch_time_budget_fails_closed_with_typed_errors():
    out = service.price_batch([request()] * 5, budget_s=0.0)
    assert all(r["error"]["code"] == "DEADLINE_EXCEEDED" for r in out)
    ok = service.price_batch([request()] * 5, budget_s=60.0)
    assert all("error" not in r for r in ok)


def test_batch_and_single_agree_when_the_batch_bound_cannot_decide():
    # 10 dp forces the batch float bound to straddle; the lean path must fall back, not diverge
    reqs = [request(yield_pct=f"{7 + k / 7:.6f}") | {"dp_amount": 10, "dp_per100": 10} for k in range(6)]
    for req, b in zip(reqs, service.price_batch(reqs), strict=True):
        s = service.price(req)
        assert b["clean_per100"] == s["prices"]["clean_per100"]
        assert b["certificate_id"] == s["certificate"]["certificate_id"]


# --------------------------------------------------------------------- CLI with out-of-sample input
def test_cli_price_accepts_lists_and_reports_bad_json(tmp_path, capsys):
    good = tmp_path / "reqs.json"
    good.write_text(json.dumps([request(), request(yield_pct="abc")]))
    assert main(["price", str(good)]) == 2  # one item is invalid -> non-zero, but no traceback
    results = json.loads(capsys.readouterr().out)
    assert "prices" in results[0] and results[1]["error"]["code"] == "INVALID_INPUT"
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(SystemExit) as ei:
        main(["price", str(bad)])
    assert ei.value.code == 2


def test_cli_demo_prices_a_user_supplied_portfolio(tmp_path, capsys):
    f = tmp_path / "portfolio.json"
    f.write_text(json.dumps([request(), {"terms": {"name": "broken"}, "settlement": "x"}]))
    assert main(["demo", "--input", str(f), "--audit-n", "20"]) == 0
    out = capsys.readouterr().out
    assert "REJECTED" in out and "PASS" in out


def test_every_public_service_raises_only_typed_errors_on_garbage():
    for fn in (service.price, service.solve, service.timeline, service.price_yield_curve, service.zspread):
        with pytest.raises(BondCertError):
            fn({"terms": {"face_value": "1", "issue_date": "2025-01-01", "maturity_date": "2024-01-01"}})
