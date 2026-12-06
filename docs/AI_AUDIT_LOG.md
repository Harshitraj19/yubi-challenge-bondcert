# AI Assistance Audit Log

Claude (Anthropic) generated most of the code and tests in this repository, working from my specification and the
challenge brief. I did not accept output on trust: every module has an adversarial or independent check, and the entries
below are the real flaws that those checks caught. Nothing here is hypothetical; each entry names the regression test
that now guards it. Entries 1–5 are flaws in AI-written *product* logic; 6–9 are flaws in AI-written *tests or tooling*
(they matter because a wrong test gives false confidence).

| # | What the AI wrote | Why it was wrong | How it was caught | Fix and guard |
|---|---|---|---|---|
| 1 | Number parsing via `Fraction(str)` | `Fraction("1e999999999")` builds a 10^999999999 integer: the process hangs and a single request becomes a denial of service | A fuzz run never finished; had to be killed | `util.to_frac` now enforces a strict decimal grammar plus length/magnitude limits. Guard: `test_extreme_numeric_strings_rejected_not_hung` |
| 2 | Decimal regex used `\d` | In Python, `\d` matches Unicode digits (e.g. Arabic-Indic), so non-ASCII numerals were accepted and normalised silently | Review of the adversarial-input strategy | Grammar uses `[0-9]` only. Guard: `test_extreme_numeric_strings_rejected_not_hung` (includes `"١٢٣"`) |
| 3 | `demand()` and curve parsing called `float()`/`int()` directly on request JSON | `None`, booleans or strings raised a bare `TypeError` and surfaced as HTTP 500 instead of a typed 422 | `test_arbitrary_json_never_crashes` | `to_float`/`to_int` coercion helpers raise `ValidationError` with the field name. Guard: same test plus `test_bad_bids_rejected` |
| 4 | Assumed 30/360 US matches QuantLib for any anchor day (1–28) | A period that starts or ends on the last day of February is 28/360 or 29/360, and QuantLib discounts by accumulated accrual fractions while BondCert places coupons whole periods apart. Observed difference 0.097 per 100 | `tests/test_quantlib_crosscheck.py` failed on a random monthly bond | Not a pricing bug: a documented convention difference (ADR-6). Cross-check restricted to anchors 1–27; `test_30_360_february_end_coupon_is_shorter` pins the amount |
| 5 | Par-bond property assumed price is exactly 100 for any anchor day | Same February-end effect: the coupon is legitimately 358/360 of regular, so the bond is a hair under par | Hypothesis shrank to `day=28, month=2, 30/360 US` | Property restricted to days 1–27 with a comment explaining why; pinned test above |
| 6 | Property test let `settlement == maturity` | The engine correctly raised `ScheduleError`; the test was asserting the wrong thing | Hypothesis counterexample | `assume(settle < maturity …)` and `k = k_raw % (n-1)` |
| 7 | Test settlement dates fell on weekends | The engine's strict settlement policy rejects non-business days (correctly) | Test failures | Dates moved to weekdays; the rejection itself has its own test |
| 8 | Expected 30/360 US Feb-28 → Mar-31 to be 33 days | End-of-February rule counts Feb-28 (a month end) as day 30, giving 30 days | Hand calculation against the day-count definition | Expectation corrected in `test_daycount_calendar.py` |
| 9 | Left scaffolding in committed code: an unused `median_of_medians_note` placeholder in `bench.py` and an odd `__import__("datetime")` expression in a test | Dead code that obscures intent | Read-through before packaging | Removed; ruff and mypy (strict) now run clean |

## Second review pass (adversarial probing of the finished engine)

A later Claude Code review pass (Claude Opus) attacked the finished system with hand-built probes and a
profiler instead of the existing tests. Every item below reproduced as a crash, a silently wrong answer or an
unbounded cost before it was fixed; each has a regression test in `tests/test_regressions.py` unless noted.

| # | What the AI wrote | Why it was wrong | Fix and guard |
|---|---|---|---|
| 10 | `oracle_units` did `int(oracle_round(...))`, and `oracle_round` returns `None` within 1e-50 of a rounding boundary | An *exact* HALF_UP tie (zero yield, redemption 100.125, 2 dp) is legitimate input: `?verify=true` raised `TypeError`, i.e. HTTP 500 on a correct price | The oracle decides ties with its own exact-rational path (written independently of the kernel); otherwise returns INCONCLUSIVE. `test_verify_on_exact_tie_agrees_instead_of_crashing` |
| 11 | `z_spread_bp` parsed without a range | `-1e20` bp made `exp(-z t)` overflow to `inf`; the JSON encoder then raised: HTTP 500 | Bounded to [-10 000, 200 000] bp plus a finiteness check. `test_out_of_range_z_spread_is_rejected` |
| 12 | Demand analysis assumed price dispersion | A flat order book gave `0/0` slopes; the API returned `null` elasticities and a meaningless local elasticity of 1.27 | Typed error when the 10-90 % price range is empty; bids parsed with the strict number grammar (booleans were accepted as 1.0). `test_flat_order_book_is_a_typed_error_not_nan` |
| 13 | `eom = bool(d.get("eom"))` | `bool("false")` is `True`: the end-of-month rule switched on silently | Only JSON booleans accepted. `test_eom_must_be_a_json_boolean` |
| 14 | Call/put dates validated only when an option happened to be priced | A call before issue was accepted and silently ignored; an off-grid put broke only some endpoints | Dates checked at parse (inside the bond's life) and at schedule build (on the coupon grid). `test_option_dates_outside_the_bond_life_are_rejected` |
| 15 | Timeline drew "record dates" 15 days before every coupon | The 15 was hard-coded: bonds without a record date showed one, bonds with a 7-day window showed the wrong one | Derived from `ex_coupon_days`. `test_timeline_record_dates_follow_the_term_sheet` |
| 16 | SEBI exercise: interest due on a call date kept its "next business day" pay date | SEBI pays interest due with a redemption on the previous business day, exactly as at maturity | Re-dated in `variant_flows`. `test_sebi_interest_on_a_call_date_is_paid_with_the_redemption` |
| 17 | Interval certification re-evaluated the whole enclosure for each of the six derived prices, using one interval `exp` per cash flow | A 2 000-request batch of 100-year monthly bonds at face 1e12 ran for over 5 minutes (a denial-of-service with valid input) | Enclosure memoised per precision; `exp(-e_k L) = exp(frac L) * exp(-L)^n_k` with integer fixed-point directed rounding. Same batch: 13 s. `test_fixed_point_enclosure_contains_the_true_value_and_tightens_with_precision` checks containment against a 200-digit reference |
| 18 | The float bound summed with `np.sum` and charged `n * eps` for n flows | Correct but loose: for long bonds the bound alone forced the slow interval tier | Single requests use correctly rounded `math.fsum` (1 eps). Measured worst actual/bound rose from 0.09 to 0.13, still a 7x margin. `test_long_monthly_bond_with_large_face_stays_on_the_float_tier` |
| 19 | Schedule cache bounded at 512 entries | Any workload over 512 distinct bonds scanned in order missed on every request (LRU sequential-scan thrash), so "warm" equalled "cold" in the benchmarks | Weight-bounded LRU (400k flows, about 130 MB) plus a per-instrument settlement-context cache |
| 20 | HTTP handlers were `async def` but ran CPU-bound pricing on the event loop; the body cap was checked after buffering the whole body | One slow request stalled `/health` and every other client; the cap did not bound memory | Pricing runs in the worker thread pool; the cap is enforced from `Content-Length` and while streaming. Batches carry a time budget and fail closed with `DEADLINE_EXCEEDED` |

One flaw in this pass came from the reviewing AI itself: its first containment test compared a 256-bit enclosure
against the 80-digit oracle (about 266 bits) and failed. The diagnosis was that the reference was too coarse, not that
the enclosure was wrong: against a 200-digit reference there were no violations at 64 or 256 bits, and the only
"violations" at 1 024 bits were of size 1e-200, the reference's own rounding. The test now uses the 200-digit reference.

Also: the AI first asserted that the elasticity estimator "recovers the true value" with a tight tolerance on truncated
data, and that yield-from-rounded-price round-trips to 1e-9. Both are statistically/numerically naive (truncation bias;
a price rounded to four decimals cannot determine the yield to nine). Tolerances were set from the actual error analysis
and commented with the reason, not simply widened until green.

## What I verified myself, independently of the AI

* The ACT/ACT SEBI and holiday rules: hand-computed expected values in `tests/test_sebi_and_schedule.py`.
* The error bound: measured against mpmath on thousands of random inputs; actual/bound never exceeded ~0.13
  (0.09 before the bound was tightened in entry 18).
* Cross-implementation parity: Excel `PRICE` formula and QuantLib.
