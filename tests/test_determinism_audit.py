"""Determinism, batch/single parity, golden snapshot and the self-audit."""

import json
import random
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from pathlib import Path

from bondcert import service
from bondcert.audit import run_audit
from bondcert.schedule import _CACHE

SAMPLES = json.loads(resources.files("bondcert").joinpath("data/sample_portfolio.json").read_text())
GOLDEN = Path(__file__).parent / "golden_sample_portfolio.json"


def snapshot():
    out = {}
    for req in SAMPLES:
        r = service.price(req)
        out[req["terms"]["isin"]] = {
            "prices": r["prices"],
            "certificate_id": r["certificate"]["certificate_id"],
            "input_sha256": r["certificate"]["input_sha256"],
            "result_sha256": r["certificate"]["result_sha256"],
        }
    return out


def test_golden_snapshot_is_stable():
    """Regression guard: any change to a quoted price, hash or certificate id must be deliberate.
    Regenerate with `python -m bondcert.cli golden` after reviewing the diff."""
    assert snapshot() == json.loads(GOLDEN.read_text())


def test_batch_equals_single_for_every_sample():
    batch = service.price_batch(SAMPLES)
    for req, b in zip(SAMPLES, batch, strict=True):
        s = service.price(req)
        for k in ("dirty_amount", "accrued_amount", "clean_amount", "dirty_per100", "accrued_per100", "clean_per100"):
            assert b[k] == s["prices"][k]
        assert b["certificate_id"] == s["certificate"]["certificate_id"]


def test_order_independence_and_cache_independence():
    first = {r["terms"]["isin"]: service.price(r)["certificate"]["certificate_id"] for r in SAMPLES}
    shuffled = SAMPLES[:]
    random.Random(1).shuffle(shuffled)
    _CACHE.clear()  # cold schedule cache must give identical answers
    second = {r["terms"]["isin"]: service.price(r)["certificate"]["certificate_id"] for r in shuffled}
    assert first == second


def test_parallel_requests_are_bit_identical_to_sequential():
    sequential = [json.dumps(service.price(r)["prices"], sort_keys=True) for r in SAMPLES] * 5
    with ThreadPoolExecutor(max_workers=8) as ex:
        parallel = list(ex.map(lambda r: json.dumps(service.price(r)["prices"], sort_keys=True), SAMPLES * 5))
    assert sequential == parallel


def test_equivalent_json_spellings_hash_identically():
    a = service.price(SAMPLES[0])["certificate"]["input_sha256"]
    spelled = json.loads(json.dumps(SAMPLES[0]))
    spelled["yield_pct"] = "9.100"  # same number, different text
    spelled["terms"]["face_value"] = 100000  # int instead of str
    assert service.price(spelled)["certificate"]["input_sha256"] == a


def test_self_audit_passes_and_is_reproducible():
    a = run_audit(250, seed=99)
    b = run_audit(250, seed=99)
    assert a["pass"] and a["disagree"] == 0 and a["bound_holds"]
    for k in ("agree", "tiers", "max_error_ratio", "rejected_by_code"):
        assert a[k] == b[k]
    assert a["tiers"].get("INTERVAL", 0) > 0  # the escalation path is genuinely exercised
