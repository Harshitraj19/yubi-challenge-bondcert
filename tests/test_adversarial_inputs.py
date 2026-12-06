"""Adversarial inputs: the engine may only return a result or raise a typed BondCertError."""

import contextlib
import copy
import json
from importlib import resources

import pytest
from hypothesis import given
from hypothesis import strategies as st

from bondcert import service
from bondcert.errors import BondCertError

SAMPLES = json.loads(resources.files("bondcert").joinpath("data/sample_portfolio.json").read_text())

json_scalars = st.one_of(
    st.none(), st.booleans(), st.integers(-10**12, 10**12), st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=12), st.sampled_from(["", "0", "-1", "1e400", "NaN", "inf", "9.1.1", "2026-13-01", "2026-02-30"]),
)
json_values = st.recursive(json_scalars, lambda c: st.one_of(st.lists(c, max_size=3), st.dictionaries(st.text(max_size=6), c, max_size=3)), max_leaves=6)


def leaf_paths(obj, prefix=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from leaf_paths(v, (*prefix, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from leaf_paths(v, (*prefix, i))
    else:
        yield prefix


def set_path(obj, path, value):
    cur = obj
    for p in path[:-1]:
        cur = cur[p]
    cur[path[-1]] = value


@given(st.integers(0, len(SAMPLES) - 1), st.data(), json_values)
def test_mutated_requests_never_crash(idx, data, value):
    req = copy.deepcopy(SAMPLES[idx])
    paths = list(leaf_paths(req))
    path = data.draw(st.sampled_from(paths))
    set_path(req, path, value)
    try:
        out = service.price(req)
        assert out["prices"]["dirty_amount"]
    except BondCertError:
        pass


@given(json_values)
def test_arbitrary_json_never_crashes(payload):
    for fn in (service.price, service.solve, service.zspread, service.demand):
        with contextlib.suppress(BondCertError):
            fn(payload)
    with contextlib.suppress(BondCertError):
        service.price_batch(payload)


@pytest.mark.parametrize("mutation", [
    {"face_value": "0"}, {"face_value": "-5"}, {"face_value": "1e13"}, {"face_value": "abc"},
    {"issue_date": "2030-01-01"}, {"maturity_date": "2400-01-01"}, {"frequency": 3}, {"frequency": True},
    {"frequency": 2.0}, {"day_count": "ACT_999"}, {"business_day": "MAYBE"}, {"calendar": "MARS"},
    {"coupon": {"type": "fixed", "rate_pct": "101"}}, {"coupon": {"type": "fixed", "rate_pct": "-1"}},
    {"coupon": {"type": "floating"}}, {"coupon": {"type": "step_up", "steps": []}},
    {"coupon": {"type": "step_up", "steps": [{"from": "2030-01-01", "rate_pct": "5"}]}},
    {"redemption_pct": "0"}, {"ex_coupon_days": -1}, {"ex_coupon_days": 99},
    {"amortization": [{"date": "2026-01-15", "pct_of_face": "100"}]},
    {"calls": [{"date": "2026-01-15", "price_pct": "0"}]},
    {"holidays": "all"}, {"first_coupon_date": "2020-01-01"},
])
def test_invalid_term_sheets_are_rejected_with_typed_errors(mutation):
    req = copy.deepcopy(SAMPLES[0])
    req["terms"].update(mutation)
    with pytest.raises(BondCertError):
        service.price(req)


def test_deeply_nested_and_huge_inputs_do_not_crash():
    nested: object = {}
    cur = nested
    for _ in range(500):
        cur["x"] = {}  # type: ignore[index]
        cur = cur["x"]  # type: ignore[index]
    for payload in (nested, {"terms": nested}, [nested] * 3, "x" * 10**6, list(range(10**5))):
        with contextlib.suppress(BondCertError):
            service.price(payload)
        with contextlib.suppress(BondCertError):
            service.price_batch(payload if isinstance(payload, list) else [payload])


def test_extreme_numeric_strings_rejected_not_hung():
    req = copy.deepcopy(SAMPLES[0])
    for bad in ("1e999999999", "9" * 400, "1/0", "0x10", "١٢٣"):
        req["yield_pct"] = bad
        with pytest.raises(BondCertError):
            service.price(req)
