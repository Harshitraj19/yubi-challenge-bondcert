**Submission Header:** Problem 1 – High-Precision Bond Pricing Engine (BondCert)
**Candidate Name:** Harshit Raj
**Institution & Roll Identifier:** VIT Vellore | 23BCE0190
**GitHub Repository Link:** https://github.com/Harshitraj19/yubi-challenge-bondcert
**Target Commit Hash:** `5be7879534f6648e5fe4c0046add172ef1b00431`

## 1. Problem Definition
Price NCD / G-Sec style bonds from a yield (and yields from a price) under real term-sheet and SEBI conventions, rounded to the paisa, at high throughput. The formula is easy; being *provably* right at the last digit is hard. Float drift near a rounding boundary, ambiguous day-count and holiday rules, and silently accepted bad input are the real failure modes. "Close" is a defect.

## 2. Solution Approach with Use Case
A desk user POSTs a term sheet, settlement date and yield (or price):
1. Input is parsed by a strict grammar into exact fractions; anything malformed becomes a typed 422, never a guess.
2. The schedule applies the conventions: six day counts incl. ACT/ACT SEBI, holiday shifts, stubs, amortisation, step-ups, calls/puts, record dates.
3. The price is rounded by the cheapest method that can *prove* it: **EXACT** (rational) → **FLOAT** (float64 with a proven error bound) → **INTERVAL** (rigorous enclosure, 64→4096 bits) → **UNRESOLVED** (typed error).
4. The response carries a certificate (tier, bound, SHA-256 of input and result) and, on request, agreement with an independent 80-digit oracle.

Also: certified yield solver, duration/convexity/DV01, yield-to-worst, Z-spread, demand elasticity with bootstrap CI.

**Trade-off:** float-first with a proof is ~230× faster than always-high-precision yet still exact; more digits alone are not a proof, and a fixed epsilon gives no guarantee.

## 3. User Interface Design
Dependency-free dashboard (`make serve`): certificate card, draggable price–yield chart (duration vs convexity), cash-flow waterfall (hatched = holiday-shifted), price time machine, demand curve, and a Constraint Lab that patches one rule and shows exactly which outputs move.

## 4. System Architecture & Technical Approach
`P = Σ cf·exp(−e·L)`, `L = (m/f)·log1p(y/m)`, with exponents from a maturity-anchored coupon grid (Excel `PRICE` structure).
Pipeline: `terms → schedule (flow-weighted LRU) → settlement context (cached) → kernel → certify → service → FastAPI/CLI`.
- FLOAT bound `2ε(8·max|x|+10+s)`: `s=1` with correctly rounded `fsum` (single), `s=n` with vectorised `np.sum` (batch).
- INTERVAL: `exp(−eL) = exp(frac·L)·exp(−L)ⁿ`, so two mpmath exponentials and then exact integer fixed point with floor/ceil endpoints. All terms are non-negative, so the enclosure is rigorous; 220 → 14 ms on a 1 200-flow bond.
- Python 3.13, NumPy, mpmath, FastAPI; hash-pinned `uv` lockfiles, `pip --require-hashes`.

## 5. Invariants, Concurrency & Edge Conditions
- Par bond = 100 exactly at y = coupon; price strictly decreasing; clean = dirty − accrued; batch ≡ single; deterministic certificates.
- Parity: Excel `PRICE` to 1e-12; QuantLib on 176 bonds per convention (worst 5e-11 per 100).
- Oracle audit: 5 000/5 000 agree on two seeds; worst actual/proven error 0.13 (bound never violated).
- Enclosure contains a 200-digit reference at 64 and 256 bits.
- Concurrency: pure functions, read-only caches, thread-local interval contexts, pricing off the event loop; 8-thread runs bit-identical.
- Edges: SEBI 366-day years, holiday/redemption shifts, negative accrued, weekend settlement, exact ties, `1e999999999`, flat order books, underflow, 8 MB bodies, batch time budget.

## 6. Empirical Benchmarks
AMD Ryzen laptop, Windows 11, Python 3.13.2, NumPy 2.5.5, one core; 2 000 seeded random bonds; raw JSON in `docs/`.
- Single request (full response + certificate): **p50 0.59 ms, p99 2.5 ms** warm; p50 1.6 ms cold.
- Vectorised kernel **105 k bonds/s**, 230× the 80-digit oracle.
- Certified batch **2.6 k bonds/s** warm, 470 cold; desk re-pricing 3.0 k req/s.
- Worst case (2 000 × 100-year monthly, face 1e12, interval tier): **> 5 min → 13 s** after optimisation.
- HTTP ≈ 210–240 req/s (generator shares the process: a floor).

## 7. Trade-off Analysis & Scalability Limits
- In-process caches over Redis: no operational dependency, but not shared across workers.
- Exact `Fraction` schedules: bit-exact conventions, but they dominate the cold path.
- Certificates are hashes: reproducible, not authenticated.
- **At 10×:** cold schedule construction (~63% of time) is the bottleneck. Remediation: integer-day arithmetic over a common denominator, then a process pool in front of the stateless engine (expected near-linear; not yet measured).
- SEBI rules are my reading of the circular, covered by hand-computed tests.

## 8. AI Assistance Audit Log
Claude (Claude Code) wrote most code; I verified it adversarially. Full log (20 entries): `docs/AI_AUDIT_LOG.md`. Examples:
1. `Fraction("1e999999999")` hung the process (a DoS). Fixed with a strict grammar and magnitude limits.
2. The oracle crashed (`int(None)`) on exact HALF_UP ties, so `?verify=true` returned 500 on a correct price. Ties are now decided by exact rational arithmetic.
3. `bool("false") == True` silently enabled the end-of-month rule. Only JSON booleans are accepted now.
4. A 2 000-bond batch of 100-year bonds took over 5 minutes (enclosure recomputed per derived price, one interval `exp` per flow). Now 13 s.
