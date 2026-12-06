# Architecture decisions

**ADR-1 · Float-first, proof-gated, fail-closed.** Quoting a price needs the correctly rounded value, not an accurate
float. Float64 is fast, so it is tried first and accepted only when the value is farther from every rounding boundary than
a *proven* error bound (`2·eps·(8·max|x| + 10 + s)`, with `s = 1` for the correctly rounded `math.fsum` of a single
request and `s = n` for the vectorised `np.sum` of a batch); otherwise an interval enclosure with precision escalation
(64→4096 bits, Ziv strategy); if even that cannot decide, a typed error. A batch row the vectorised bound cannot decide
falls back to the single-request path before escalating, so batch and single answers are identical. Rejected alternatives: always use `Decimal`/mp
(≈230× slower, and "high precision" is not a proof); float with a fixed epsilon (no guarantee).

**ADR-2 · Exponents from grid positions.** Each cash flow's discount exponent is its coupon-grid position minus the
settlement's, where the settlement's position is `index + fraction` with the fraction from the day-count convention.
The grid is anchored on maturity, so first-coupon stubs and end-of-month cases fall out without special code. This is
the textbook/Excel `PRICE` structure (whole periods after the first coupon), which is why it matches Excel to 1e-12.

**ADR-3 · SEBI conventions.** ACT/ACT SEBI uses 366 in the denominator for an interest period inside a leap year; coupon
dates on holidays are paid the next business day with unchanged amount and unchanged schedule; redemption and maturity
interest fall back to the previous business day; the optional 15-day record date drops the coupon and gives negative
accrued. These are my reading of the circular and are covered by hand-computed tests.

**ADR-4 · Strict input.** Numbers are parsed to exact `Fraction` by a strict grammar with magnitude limits (see audit-log
#1); JSON floats are converted through their shortest repr so `9.1` means exactly 9.1, and decimal strings are the canonical form. Weekend settlement is rejected with the next business day suggested
(`settlement_policy: roll_following` opts into rolling). Yields are bounded to −50…500%. Limits: 100-year tenor, 1300
periods, 20 000 bonds per batch, 8 MB bodies.

**ADR-5 · Certificates are hashes, not signatures.** SHA-256 over the canonical JSON of the normalised input and of the
rounded result gives reproducibility and tamper-evidence of a *stored* result. Authenticity would need a key; deliberately
out of scope (no secrets in a take-home repository).

**ADR-6 · 30/360 US February-end.** Under 30/360 US a period that starts on the last day of February but ends on a
non-last day (or the reverse) is 28/360 or 29/360 long. BondCert prices that coupon at its day-count amount but discounts
whole periods; QuantLib discounts by the accumulated accrual fractions. The two differ by up to ~0.1 per 100 on a
February-anchored 30/360 bond. Choice: stay with whole periods (consistent with Excel `PRICE` structure and with ISMA
street yield maths); the QuantLib cross-check is therefore scoped to anchor days 1–27 and the Feb-end amount is pinned.

**ADR-7 · No hard-coded market logic.** Holiday calendars are inputs; the bundled `IN_SAMPLE_FIXED` calendar is labelled
a sample. The sample par curve is labelled illustrative. Nothing looks prices up.

**ADR-8 · Dependency pinning.** `requirements.in` → `uv pip compile --generate-hashes` → `requirements.lock`; installs use
`--require-hashes --no-deps`, so an unpinned transitive dependency fails the build instead of drifting.

**ADR-9 · Demand model.** Elasticity from a log-log fit of the empirical cumulative demand curve, 95% CI by bootstrap
(adaptive replicate count, fixed seed → reproducible), linked to duration to translate a price elasticity into a yield
sensitivity. The bundled order book is synthetic and labelled so.

**ADR-10 · In-process state.** Schedules are cached in an in-process LRU bounded by *total cash-flow count* (400k flows,
about 130 MB measured), not entry count: an entry-count bound either wastes memory on short bonds or thrashes on large
books (the original 512-entry cache missed on every request of a 2 000-bond scan). Each schedule also memoises its last
8 settlement contexts, which makes the desk workload (same instrument, many yields) skip all exact arithmetic. Not shared
across processes; the engine is otherwise pure, so a process pool or replicas scale it without coordination.

**ADR-11 · Interval tier as integer fixed point.** Every positive discount exponent is `n − frac` with integer `n`, so
`exp(−e·L) = exp(frac·L)·exp(−L)^n`. Only those two exponentials are enclosed with mpmath intervals; the sum is then
carried in exact integers with `bits` fractional bits, lower endpoints floored and upper endpoints ceiled. Every quantity
is non-negative, so monotonicity makes this a rigorous enclosure. Cost: ~14 ms instead of ~220 ms (measured) for a 1 200-flow bond.
Trade-off: the width grows by about one unit of 2^-bits per operation; escalation absorbs it, and a test checks
containment against a 200-digit reference at 64 and 256 bits.

**ADR-12 · Never block the event loop; bound every request.** Handlers parse the body on the event loop (with the 8 MB cap
enforced from `Content-Length` and while streaming) and run pricing in Starlette's worker threads, so `/health` and other
clients stay responsive. A batch carries a wall-clock budget (120 s); items after it fail closed with
`DEADLINE_EXCEEDED`, never with a partial or guessed price.
