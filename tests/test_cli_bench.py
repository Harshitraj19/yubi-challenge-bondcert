"""Smoke tests for the CLI and the benchmark harness (they must run, and must not lie)."""

import json

from bondcert import bench, cli


def test_demo_passes_and_prices_every_sample(capsys):
    assert cli.main(["demo", "--audit-n", "40"]) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and out.count("BC-") == 12 and "AGREE" in out


def test_audit_command_returns_json_and_success(capsys):
    assert cli.main(["audit", "-n", "30", "--seed", "5"]) == 0
    assert json.loads(capsys.readouterr().out)["pass"] is True


def test_price_command_from_file_and_typed_error(tmp_path, capsys):
    from importlib import resources

    sample = json.loads(resources.files("bondcert").joinpath("data/sample_portfolio.json").read_text())[0]
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps(sample))
    assert cli.main(["price", str(ok)]) == 0
    assert "certificate_id" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**sample, "yield_pct": "1e999999999"}))
    assert cli.main(["price", str(bad)]) == 2
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "INVALID_INPUT"


def test_golden_regeneration_matches_committed_file(tmp_path):
    out = tmp_path / "g.json"
    assert cli.main(["golden", "--out", str(out)]) == 0
    committed = json.loads((__import__("pathlib").Path(__file__).parent / "golden_sample_portfolio.json").read_text())
    assert json.loads(out.read_text()) == committed


def test_benchmark_components_run_and_are_sane():
    reqs = bench.make_workload(60, seed=3)
    single = bench.bench_single(reqs[:30])
    warm = single["warm_schedule_cache"]
    assert warm["p50_us"] > 0 and warm["p99_us"] >= warm["p50_us"]
    kernel = bench.bench_kernel(reqs, reps=3)
    assert kernel["vectorised_bonds_per_s"]["median"] > 1000
    assert kernel["speedup_vectorised_vs_oracle"] > 1
    batch = bench.bench_batch(reqs, reps=2)
    assert batch["warm_bonds_per_s"]["median"] > 0
    cert = bench.bench_certification(reps=5)
    assert cert
    q = bench.quick_bench()
    assert q["speedup_vs_80digit_oracle"] > 1


def test_http_benchmark_smoke():
    r = bench.bench_http(requests_n=24, workers=(1, 4))
    assert r


def test_repricing_benchmark_smoke():
    r = bench.bench_repricing(n_bonds=5, yields_each=4, reps=2)
    assert r["requests"] == 20 and r["warm_requests_per_s"]["median"] > 0
