"""Benchmark harness.

Methodology (stated so the numbers can be audited):

* every measurement is repeated ``reps`` times after a warm-up run that is discarded,
* latencies are reported as p50/p95/p99 over individual calls, throughputs as the median of the
  repeats with a 95 % bootstrap confidence interval on that median (fixed seed),
* workloads are seeded random bonds from ``audit.random_request`` (all day counts, conventions,
  coupon types), re-parameterised to the market-standard 2 / 4 decimal places,
* the environment (CPU model, cores, Python, NumPy) is captured with every run.

Layers are measured separately so the speedups are attributable:
``kernel`` (vectorised float64 pricing only) < ``batch`` (parse + schedule + kernel + certified
rounding + digests, schedules cached) < ``single`` (one request incl. cash-flow table, risk,
certificate) < ``http`` (real socket, JSON, uvicorn).
"""

from __future__ import annotations

import os
import platform
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import numpy as np

from . import __version__, service
from .audit import random_request
from .errors import BondCertError
from .kernel import log_discount_per_period, price_float, price_float_matrix
from .oracle import oracle_dirty
from .schedule import _CACHE


def environment() -> dict[str, Any]:
    cpu = "unknown"
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
    except OSError:
        cpu = platform.processor() or "unknown"
    return {
        "bondcert": __version__,
        "python": platform.python_version(),
        "numpy": np.__version__,
        "platform": platform.platform(),
        "cpu": cpu,
        "logical_cores": os.cpu_count(),
    }


def percentiles(samples_s: list[float]) -> dict[str, float]:
    a = np.array(samples_s) * 1e6
    return {
        "n": int(a.size),
        "p50_us": float(np.percentile(a, 50)),
        "p95_us": float(np.percentile(a, 95)),
        "p99_us": float(np.percentile(a, 99)),
        "mean_us": float(a.mean()),
        "max_us": float(a.max()),
    }


def median_ci(samples: list[float], seed: int = 1, b: int = 2000) -> dict[str, float]:
    rng = np.random.Generator(np.random.PCG64(seed))
    a = np.array(samples)
    meds = np.median(rng.choice(a, size=(b, a.size), replace=True), axis=1)
    return {
        "median": float(np.median(a)),
        "ci95_lo": float(np.percentile(meds, 2.5)),
        "ci95_hi": float(np.percentile(meds, 97.5)),
        "reps": int(a.size),
    }


def make_workload(n: int, seed: int = 11) -> list[dict[str, Any]]:
    """n valid, seeded requests at market-standard rounding (2 / 4 dp)."""
    rng = random.Random(seed)
    out: list[dict[str, Any]] = []
    while len(out) < n:
        req = random_request(rng)
        req["dp_amount"], req["dp_per100"] = 2, 4
        try:
            service.prepare(req)
        except BondCertError:
            continue
        out.append(req)
    return out


def _clear_cache() -> None:
    _CACHE.clear()


def bench_single(reqs: list[dict[str, Any]]) -> dict[str, Any]:
    _clear_cache()
    cold, warm = [], []
    for r in reqs:
        t0 = time.perf_counter()
        service.price(r)
        cold.append(time.perf_counter() - t0)
    for r in reqs:
        t0 = time.perf_counter()
        service.price(r)
        warm.append(time.perf_counter() - t0)
    return {"cold_schedule_cache": percentiles(cold), "warm_schedule_cache": percentiles(warm)}


def bench_batch(reqs: list[dict[str, Any]], reps: int = 7) -> dict[str, Any]:
    n = len(reqs)
    service.price_batch(reqs)  # warm-up (also fills the schedule cache)
    warm = []
    for _ in range(reps):
        t0 = time.perf_counter()
        service.price_batch(reqs)
        warm.append(n / (time.perf_counter() - t0))
    cold = []
    for _ in range(max(3, reps // 2)):
        _clear_cache()
        t0 = time.perf_counter()
        service.price_batch(reqs)
        cold.append(n / (time.perf_counter() - t0))
    return {"bonds": n, "warm_bonds_per_s": median_ci(warm), "cold_bonds_per_s": median_ci(cold)}


def bench_kernel(reqs: list[dict[str, Any]], reps: int = 9) -> dict[str, Any]:
    preps = [service.prepare(r) for r in reqs]
    kmax = max(p.ctx.cf_float.size for p in preps)
    n = len(preps)
    cf = np.zeros((n, kmax))
    e = np.zeros((n, kmax))
    big_l = np.empty(n)
    for i, p in enumerate(preps):
        k = p.ctx.cf_float.size
        cf[i, :k], e[i, :k] = p.ctx.cf_float, p.ctx.e_float
        assert p.y is not None
        big_l[i] = log_discount_per_period(p.y, p.m, p.ctx.frequency)
    price_float_matrix(cf, e, big_l)
    vec = []
    for _ in range(reps):
        t0 = time.perf_counter()
        price_float_matrix(cf, e, big_l)
        vec.append(n / (time.perf_counter() - t0))
    sample = preps[: min(n, 400)]
    t0 = time.perf_counter()
    for p in sample:
        price_float(p.ctx.cf_float, p.ctx.e_float, log_discount_per_period(p.y, p.m, p.ctx.frequency))  # type: ignore[arg-type]
    scalar = len(sample) / (time.perf_counter() - t0)
    t0 = time.perf_counter()
    for p in sample:
        oracle_dirty(p.ctx, p.y, p.m)  # type: ignore[arg-type]
    oracle = len(sample) / (time.perf_counter() - t0)
    vec_ci = median_ci(vec)
    return {
        "bonds": n,
        "vectorised_bonds_per_s": vec_ci,
        "scalar_numpy_bonds_per_s": scalar,
        "oracle_80digit_bonds_per_s": oracle,
        "speedup_vectorised_vs_oracle": vec_ci["median"] / oracle,
        "speedup_vectorised_vs_scalar": vec_ci["median"] / scalar,
    }


def bench_repricing(n_bonds: int = 50, yields_each: int = 40, reps: int = 5) -> dict[str, Any]:
    """The realistic desk workload: the same instruments re-priced at many yields (a yield ladder,
    an intraday refresh). The schedule is built once per instrument and reused from the cache."""
    base = make_workload(n_bonds, seed=31)
    reqs = [{**b, "yield_pct": f"{5 + 0.1 * j:.2f}"} for b in base for j in range(yields_each)]
    rates = []
    for _ in range(reps):
        t0 = time.perf_counter()
        service.price_batch(reqs)
        rates.append(len(reqs) / (time.perf_counter() - t0))
    _clear_cache()
    t0 = time.perf_counter()
    service.price_batch(reqs)
    cold = len(reqs) / (time.perf_counter() - t0)
    return {"requests": len(reqs), "distinct_instruments": n_bonds, "warm_requests_per_s": median_ci(rates),
            "cold_requests_per_s": cold}


def bench_certification(reps: int = 200) -> dict[str, Any]:
    """Cost of the certified-rounding tiers on one 10-year semi-annual bond."""
    base = {
        "terms": {"face_value": "1000000", "issue_date": "2024-01-15", "maturity_date": "2034-01-15",
                  "coupon": {"type": "fixed", "rate_pct": "8.125"}, "frequency": 2,
                  "day_count": "ACT_ACT_SEBI", "business_day": "NONE"},
        "settlement": "2026-03-20", "yield_pct": "9.1234567",
    }
    out = {}
    for label, dp in (("float_tier_dp2", 2), ("interval_tier_dp10", 10)):
        req = {**base, "dp_amount": dp, "dp_per100": dp}
        service.price(req)
        t: list[float] = []
        tier = ""
        for _ in range(reps):
            t0 = time.perf_counter()
            res = service.price(req)
            t.append(time.perf_counter() - t0)
            tier = res["certificate"]["tier"]
        out[label] = {**percentiles(t), "tier": tier}
    return out


def bench_http(requests_n: int = 600, workers: tuple[int, ...] = (1, 8, 32)) -> dict[str, Any]:
    import httpx
    import uvicorn

    from .api import app

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    reqs = make_workload(requests_n, seed=21)
    results: dict[str, Any] = {}
    # One keep-alive client per load-generator thread, created before the clock starts. (Creating an
    # httpx.Client per request builds a fresh SSL context and TCP connection each time; on Windows
    # that alone capped the measurement at ~2 req/s and measured the client, not the server.)
    clients: list[httpx.Client] = []
    try:
        for w in workers:
            lat: list[float] = []
            lock = threading.Lock()
            local = threading.local()

            def one(r: dict[str, Any], lat: list[float] = lat, lock: threading.Lock = lock,
                    local: threading.local = local) -> None:
                c = getattr(local, "client", None)
                if c is None:
                    c = local.client = httpx.Client(base_url=base, timeout=30)
                    with lock:
                        clients.append(c)
                t0 = time.perf_counter()
                resp = c.post("/v1/price", json=r)
                dt = time.perf_counter() - t0
                assert resp.status_code == 200
                with lock:
                    lat.append(dt)

            with ThreadPoolExecutor(max_workers=w) as ex:
                list(ex.map(one, reqs[: max(w, 1) * 2]))  # warm-up: open every worker's connection
                lat.clear()
                t_start = time.perf_counter()
                list(ex.map(one, reqs))
                wall = time.perf_counter() - t_start
            results[f"concurrency_{w}"] = {**percentiles(lat), "requests_per_s": requests_n / wall}
    finally:
        for c in clients:
            c.close()
        server.should_exit = True
        thread.join(timeout=5)
    return results


def quick_bench() -> dict[str, Any]:
    """~2 s snapshot for the UI scoreboard."""
    reqs = make_workload(300, seed=5)
    kernel = bench_kernel(reqs, reps=5)
    _clear_cache()
    lat = []
    for r in reqs[:200]:
        t0 = time.perf_counter()
        service.price(r)
        lat.append(time.perf_counter() - t0)
    return {
        "single_request": percentiles(lat),
        "kernel_bonds_per_s": kernel["vectorised_bonds_per_s"]["median"],
        "speedup_vs_80digit_oracle": kernel["speedup_vectorised_vs_oracle"],
        "environment": environment(),
    }


def full_bench(n: int = 2000) -> dict[str, Any]:
    reqs = make_workload(n, seed=11)
    result: dict[str, Any] = {"environment": environment(), "workload": {"bonds": n, "seed": 11}}
    result["kernel"] = bench_kernel(reqs)
    result["batch"] = bench_batch(reqs)
    result["single"] = bench_single(reqs[:600])
    result["repricing"] = bench_repricing()
    result["certification"] = bench_certification()
    result["http"] = bench_http()
    return result
