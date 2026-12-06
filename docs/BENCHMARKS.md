# Benchmarks

Raw data: `docs/benchmark_results.json` (produced by `make bench`, i.e. `python -m bondcert bench -n 2000`).
Reproduce with the same command; the harness lives in `src/bondcert/bench.py`.

**Environment (this run).** AMD Ryzen laptop CPU (AMD64 family 25 model 80), 16 logical cores, Windows 11, Python 3.13.2,
NumPy 2.5.5, BondCert 1.0.0, under uncontrolled laptop conditions (other applications running). Everything runs in one
process on one core (the GIL), so core count is irrelevant except for HTTP. An earlier run on a shared 2-vCPU Linux Xeon
VM measured the vectorised kernel 3-4x faster (436-574 k bonds/s; NumPy's SIMD `exp` differs by platform build), so
compare ratios across machines, not absolute numbers. Confidence intervals are *within-run* noise only.

**Workload.** 2 000 seeded random bonds (all day counts, frequencies, coupon types, business-day rules; seed 11), plus a
"desk" workload of 50 instruments x 40 yields.

| Measurement | Result | Notes |
|---|---|---|
| Single request, full response, warm cache | p50 0.59 ms · p95 1.6 ms · p99 2.5 ms | 600 requests: cash flows, risk, certificate |
| Single request, cold cache | p50 1.6 ms · p95 8.9 ms · p99 12.6 ms | includes exact schedule construction |
| Vectorised kernel | 105 k bonds/s (95% CI 96 k–110 k) | NumPy, one call for the whole batch |
| Scalar NumPy loop | 30 k bonds/s | vectorisation gives 3.6x |
| 80-digit oracle | 458 bonds/s | the kernel is 230x faster |
| Certified batch, distinct instruments, warm | 2.6 k bonds/s (95% CI 2.45 k–2.63 k) | parse + certified rounding + digests |
| Certified batch, distinct instruments, cold | 470 bonds/s | dominated by exact schedule construction |
| Desk re-pricing, 50 instruments x 40 yields | 3.0 k req/s (95% CI 2.4 k–3.2 k) | schedule and settlement context built once per instrument |
| Certification cost (one 10-year bond) | FLOAT tier 0.55 ms · INTERVAL tier 1.02 ms (10 dp) | per request, p50 |
| HTTP, loopback, keep-alive | 206 req/s at c=1 (p50 4.7 ms) · 212 at c=8 · 236 at c=32 | load generator shares the process and GIL: a floor |

## What changed in the optimisation pass (same machine, before → after)

| Scenario | Before | After | Cause |
|---|---|---|---|
| 2 000-request batch, 100-year monthly bond, face 1e12 (interval tier) | > 300 s (killed) | 13 s | enclosure computed once per precision instead of once per derived price; `exp(frac·L)·exp(−L)^n` in integer fixed point instead of one interval `exp` per flow |
| Same bond, one request | ~220 ms | 13.6 ms | as above |
| Warm vs cold batch, 2 000 distinct bonds | warm = cold (0% cache hits) | 2.6 k vs 470 bonds/s (5.5x) | the 512-entry LRU thrashed on any scan larger than 512 bonds; now bounded by 400k cash flows (~130 MB) |
| FLOAT tier on a 30-year monthly bond, face 1e11, 2 dp | impossible (bound ~0.8 rounding units) | FLOAT (bound ~0.07 units) | correctly rounded `math.fsum` makes the summation term 1·eps instead of n·eps |
| HTTP load test | 2 req/s | 206–236 req/s | harness built a new HTTP client (SSL context + TCP connection) per request; it measured the client |
| `/health` during a long batch | blocked (pricing ran on the event loop) | responsive | pricing moved to the worker thread pool |

The underflow guard added to the vectorised kernel costs about 8% of raw kernel throughput (measured 112–119 k vs
103–105 k bonds/s), i.e. under 1% of end-to-end batch time; it is kept because it closes a soundness gap in the bound.

## Where the time goes (and the 10× plan)

Profile of a cold `price_batch` on 1 000 distinct instruments (cProfile):

| Component | Share of time |
|---|---|
| `build_schedule` (exact `Fraction` arithmetic for dates, accruals, amounts) | ≈ 63% |
| `SettleContext` (exponents and accrued) | ≈ 24% |
| Numeric kernel + certification (`price_prepared_lean`) | ≈ 6% |
| Input parsing | ≈ 5% |

Warm (both caches hit), the remaining cost is input parsing and hashing (≈ 45%) and certified rounding (≈ 20%).

The numeric kernel is not the bottleneck; **exact-rational schedule construction is**. A realistic 10× path:

1. Replace per-date `Fraction` arithmetic in `build_schedule` with integer arithmetic over a common denominator (the
   Fractions exist for exactness; integers keep it exact). Estimate from the profile (not yet implemented or measured): removing most of the 64% would give roughly 2–3× on distinct instruments.
2. A process pool in front of the stateless engine for batches: near-linear in cores (the engine holds no mutable global
   state beyond the cache, and results are bit-identical regardless of worker).
3. Cache schedules across requests with a shared store only if the workload actually re-prices instruments across
   workers; in-process, the warm path is already 5.5x the cold one.

Not claimed: GPU/JIT speed-ups or multi-node numbers; neither was measured.
