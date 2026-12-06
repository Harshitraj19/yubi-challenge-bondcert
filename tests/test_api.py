"""HTTP API: contracts, typed errors, limits and fail-closed behaviour."""

import json
from importlib import resources

import pytest
from fastapi.testclient import TestClient

from bondcert.api import app
from helpers import request

client = TestClient(app, raise_server_exceptions=False)


def sample():
    return json.loads(resources.files("bondcert").joinpath("data/sample_portfolio.json").read_text())


def test_health_and_index_and_static():
    assert client.get("/health").json()["status"] == "ok"
    assert "BondCert" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/nope").status_code == 404


def test_price_endpoint_returns_certified_result_with_oracle():
    r = client.post("/v1/price?verify=true", json=request())
    assert r.status_code == 200
    body = r.json()
    assert body["certificate"]["oracle"]["status"] == "AGREE"
    assert body["certificate"]["certificate_id"].startswith("BC-")
    assert set(body["prices"]) >= {"dirty_per100", "clean_per100", "accrued_per100"}
    assert len(body["certificate"]["input_sha256"]) == 64


@pytest.mark.parametrize("payload,code", [
    ({}, "INVALID_INPUT"),
    ({"terms": {}, "settlement": "2026-01-01", "yield_pct": "9"}, "INVALID_INPUT"),
    ({**request(), "yield_pct": "501"}, "INVALID_INPUT"),
    ({**request(), "yield_pct": "abc"}, "INVALID_INPUT"),
    ({**request(), "settlement": "2026-02-30"}, "INVALID_INPUT"),
    ({**request(), "compounding": 3}, "INVALID_INPUT"),
    ({**request(), "dp_amount": 99}, "INVALID_INPUT"),
    ([], "INVALID_INPUT"),
])
def test_invalid_requests_get_typed_422(payload, code):
    r = client.post("/v1/price", json=payload)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == code


def test_malformed_json_and_oversized_body():
    r = client.post("/v1/price", content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_INPUT"
    big = client.post("/v1/price", content=b" " * (9 * 1024 * 1024))
    assert big.status_code == 422


def test_batch_isolates_bad_items_and_matches_single_prices():
    items = sample()
    bad = {"terms": {"issue_date": "x"}, "settlement": "2026-12-07", "yield_pct": "9"}
    r = client.post("/v1/price/batch", json=[*items, bad]).json()
    assert r["count"] == len(items) + 1 and r["errors"] == 1
    assert "error" in r["results"][-1]
    for item, res in zip(items, r["results"], strict=False):
        single = client.post("/v1/price", json=item).json()
        assert res["clean_per100"] == single["prices"]["clean_per100"]
        assert res["certificate_id"] == single["certificate"]["certificate_id"]


def test_batch_limit_enforced():
    r = client.post("/v1/price/batch", json=[request()] * 20001)
    assert r.status_code == 422


def test_yield_endpoint_with_options():
    req = {**request(), "yield_pct": None, "price": {"clean_per100": "101.25"}}
    body = client.post("/v1/yield", json=req).json()
    assert float(body["solved_yield"]["yield_pct"]) > 0
    assert body["yield_to_worst_pct"]


def test_chart_endpoints():
    pyc = client.post("/v1/chart/price-yield", json=request()).json()
    assert len(pyc["yields_pct"]) == len(pyc["dirty_amount"]) == 161
    assert pyc["dirty_amount"][0] > pyc["dirty_amount"][-1]
    tl = client.post("/v1/chart/timeline", json=request()).json()
    assert len(tl["dates"]) > 50 and len(tl["dates"]) == len(tl["clean_per100"])


def test_lab_diff_reports_exactly_what_changed():
    base = sample()[0]
    r = client.post("/v1/lab/diff", json={"request": base, "patch": {"terms": {"day_count": "ACT_360"}}}).json()
    fields = {row["field"] for row in r["changed"]}
    assert "prices.clean_per100" in fields or "prices.dirty_per100" in fields
    assert r["cashflows_changed"] is True
    same = client.post("/v1/lab/diff", json={"request": base, "patch": {}}).json()
    assert same["changed"] == [] and same["cashflows_changed"] is False
    assert client.post("/v1/lab/diff", json={"request": base}).status_code == 422


def test_zspread_demand_audit_bench_endpoints():
    z = client.post("/v1/zspread", json={"terms": request()["terms"], "settlement": "2026-03-20", "z_spread_bp": "100"})
    assert z.status_code == 200 and z.json()["z_spread_bp"] == pytest.approx(100)
    d = client.post("/v1/demand", json={"synthetic": {"seed": 1, "n": 200}, "issue_size": 1e8})
    assert d.status_code == 200 and d.json()["elasticity_global"] < 0
    a = client.get("/v1/audit?n=40&seed=3").json()
    assert a["pass"] is True and a["disagree"] == 0
    assert client.get("/v1/audit?n=999999").status_code == 422
    b = client.get("/v1/bench").json()
    assert b["kernel_bonds_per_s"] > 1e4


def test_conventions_and_samples_listing():
    c = client.get("/v1/conventions").json()
    assert "ACT_ACT_SEBI" in c["day_counts"] and c["rounding"] == "HALF_UP"
    assert len(client.get("/v1/samples").json()) == 12


def test_unexpected_exception_returns_500_without_leaking(monkeypatch):
    from bondcert import service

    def boom(*a, **k):
        raise RuntimeError("secret internals")

    monkeypatch.setattr(service, "price", boom)
    r = client.post("/v1/price", json=request())
    assert r.status_code == 500
    assert "secret" not in r.text and r.json()["error"]["code"] == "INTERNAL_ERROR"
