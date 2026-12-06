# Technical defense sheet (for the live round)

## 90-second pitch
"Pricing a bond is a sum of discounted cash flows. The interesting part is that the *quoted* price is a rounded number, and
float64 can round the wrong way near a boundary. So BondCert does not just compute a price, it proves the rounding. It tries
float64 first with a proven error bound; if the value is too close to a rounding boundary it escalates to interval
arithmetic with growing precision; if even that cannot decide it returns an error. Every result has a certificate with the
tier, the bound and hashes of the input and output, and an independent 80-digit oracle can re-verify it. I tested it
against Excel PRICE, against QuantLib, against the oracle on thousands of random bonds, with Hypothesis properties, and with
adversarial inputs. The audit log lists the bugs the AI introduced and how the tests caught them."

## Numbers to know cold
* Float bound: `2·eps·(8·max|x| + 10 + s)`, `s = 1` for `math.fsum` (single request), `s = n` for `np.sum` (batch);
  observed worst actual/bound ≈ 0.13 (never ≥ 1; it was 0.09 before the bound was tightened from `n` to `1`).
* Oracle audits: 5 000/5 000 agree on two seeds (20260606, 424242); ~82% FLOAT, ~17% INTERVAL, ~1% EXACT; 0 disagreements. (The audit generator deliberately includes high-precision-amount requests, so INTERVAL is over-represented relative to a normal desk flow.)
* QuantLib: 176 regular bonds per convention, worst difference ≈ 5e-11 per 100. Excel `PRICE`: 1e-12.
* Latency (Ryzen laptop, Windows): warm p50 0.59 ms, p99 2.5 ms (full response). Kernel 105 k bonds/s (230x the oracle;
  3-4x higher on the Linux Xeon run). Certified batch 2.6 k bonds/s warm, 470 cold. HTTP ~210-240 req/s (a floor).
* Worst case fixed: 2 000 x 100-year monthly bonds at face 1e12 took > 5 min; now 13 s (fixed-point enclosure, ADR-11).
* Cold bottleneck: ~63% exact-Fraction schedule building, ~24% settlement context, < 7% numeric kernel.

## Pillar 1 — Correctness & invariants (35%)
**Q: How do you know the last digit is right?** Three independent lines: (1) the proven bound plus the rounding-boundary
test, so a wrong round is impossible when FLOAT is accepted; (2) interval arithmetic fallback, whose enclosure is rigorous
by construction (two exponentials enclosed by mpmath, the rest in integer fixed point with floored lower and ceiled
upper endpoints; all terms are non-negative so monotonicity makes it rigorous; tested against a 200-digit reference);
(3) the oracle uses a different formula (direct power in 80 digits) and shares no code with the kernel, so
a shared bug cannot hide.
**Q: What if the bound is wrong?** The audit measures actual error / bound on thousands of cases: max ≈ 0.13. A violation
would flip `bound_holds` to false and fail the audit and CI.
**Q: Name three invariants.** Par bond is exactly 100 at y = coupon on a coupon date; price strictly decreasing in yield;
clean = dirty − accrued exactly (all in `tests/test_invariants.py`). Also batch ≡ single and order independence.
**Q: Why does the QuantLib test only use anchor days 1–27?** Honest answer: 30/360 US February-end periods are 28/360 long;
QuantLib discounts by accumulated accrual fractions, BondCert by whole periods. I found this when the cross-check failed
(audit log #4), documented it (ADR-6), and pinned the Feb-end coupon amount in a test. It is a convention difference, not
a numeric error.
**Q: SEBI specifics?** 366-day denominator in a leap interest year; holiday coupon paid next business day with unchanged
amount and schedule; redemption on the previous business day; optional 15-day record date → negative accrued.
**Admit:** these follow my reading of the circular, verified by hand-computed tests, not by an external implementation.

## Pillar 2 — Software engineering rigor (25%)
**Robustness under load:** pricing runs in the worker thread pool (never on the event loop), the body cap is enforced
while streaming, batches have a 120 s budget with typed `DEADLINE_EXCEEDED`, and caches are bounded by cash-flow weight.
**Pinning:** `uv` lockfiles with hashes; `pip --require-hashes --no-deps` (an unpinned transitive dependency fails the build).
**Layering:** parse → schedule → kernel → certify → service → API/CLI. Pure functions; the only mutable state is a flow-weighted
LRU schedule cache (with per-instrument settlement-context memo; numpy arrays are read-only) and a thread-local interval context.
**Tests:** unit, Hypothesis properties (profiles ci/default/thorough), golden snapshot, parity (Excel, QuantLib), adversarial
fuzzing (never a 500, never a hang), determinism under 8 threads. mypy strict and ruff clean. CI also builds the Docker test stage.
**Error model:** typed errors with codes; unexpected exceptions return a generic 500 without internals.
**Admit:** I could not build the Docker image in my authoring sandbox (no daemon); the install path was verified in a clean
venv from the same hash-pinned lock, and CI builds the image.

## Pillar 3 — Performance & quantitative depth (20%)
**Q: Why not just use Decimal everywhere?** ~230× slower, and "more digits" is not a proof; the tiers give speed *and* a guarantee.
**Q: Biggest bottleneck?** Cold: exact-Fraction schedule construction (~63%), not the maths (< 7%). Warm (cached
schedule and settlement context): parsing and hashing. Plan: integer
arithmetic in schedule building, then a process pool. I have **not** implemented or measured either (BENCHMARKS.md says so).
**Q: Why are HTTP numbers modest?** The load generator runs in the same process and shares the GIL; treat as a floor.
(An earlier harness built a new HTTP client per request and reported 2 req/s on Windows. It was measuring the client;
fixed with one keep-alive client per thread.)
**Quant depth to mention:** certified bracket for the yield solver, convexity-corrected price–yield picture, Z-spread by
curve bootstrap, elasticity with bootstrap CI linked to duration, yield-to-worst with call/put.

## Pillar 4 — Technical defense (20%)
Likely traps: (a) "Is the certificate a signature?" No: a SHA-256 hash; integrity and reproducibility, not authenticity
(ADR-5). (b) "Is the holiday list real?" No, a labelled sample; real holidays go in `terms.holidays`. (c) "Is the demand
book real?" Synthetic and labelled. (d) "Did AI write this?" Yes, most of it; the audit log lists twenty real flaws and the
tests that now guard them (including a second adversarial review pass that found a 500 on exact rounding ties and a
5-minute batch); the SEBI rules, bounds and parity checks were validated independently.

## Live-modification drills (practise each once)
1. **Switch rounding to HALF_EVEN.** Change `round_half_up` in `certify.py` *and* `oracle_round` plus `_half_up_exact`
   in `oracle.py` (the two sides are deliberately separate; changing one makes the oracle audit fail, which is the point). Run `make test`; regenerate the
   golden file only if a tie case moved (`python -m bondcert golden`).
2. **Add a day count (e.g. ACT/364).** Add the member to `DayCount` and a branch in `year_fraction` (`daycount.py`).
   `/v1/conventions` and the audit generator pick it up automatically; add a hand-computed test.
3. **Change the record date from 15 to 7 days.** No code change: it is an input (the time machine's record-date markers
   follow it). Constraint Lab patch
   `{"terms": {"ex_coupon_days": 7}}` shows the accrued and price delta.
4. **Add a compounding frequency (e.g. 3).** Extend `COMPOUNDING_ALLOWED` in `terms.py`; the kernel is generic in `m`.
   Check `parse_compounding` and add a par-bond property case.
5. **Tighten the yield range to −10…100%.** Change `YIELD_MIN_PCT`/`YIELD_MAX_PCT` in `terms.py`; keep the solver bracket
   (`Y_LO`, `Y_HI` in `solver.py`) at least as wide; update `test_adversarial_inputs.py` boundary cases.
6. **Add a holiday.** Pass `"holidays": ["2027-03-15"]` in the request; show the shifted payment in the waterfall (hatched bar)
   and the ◆ marker in the time machine.
