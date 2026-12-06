"""Self-audit: adversarial fuzzing of the engine against the independent 80-digit oracle.

``run_audit(n, seed)`` generates ``n`` random, structurally diverse bonds (all six day counts,
all four business-day rules, fixed/zero/step-up/amortising, stubs, end-of-month, ex-coupon windows,
every compounding convention, yields from -2 % to 25 %), prices each through the production
path, and checks:

1. the certified rounded prices equal the oracle's (dirty, clean, per-100 and amount),
2. the float error bound really bounds the true error (``max_error_ratio`` must stay below 1),
3. clean + accrued = dirty, within the proven float bound,
4. price is strictly decreasing in yield (1 bp bump),
5. determinism: re-pricing gives the identical certificate id.

The run is seeded, so a failure is a reproducible bug report, not a flaky test.
"""

from __future__ import annotations

import random
import time
from datetime import date
from fractions import Fraction
from typing import Any

from .daycount import DayCount, add_months
from .errors import BondCertError
from .kernel import dirty_quantity, log_discount_per_period, price_float
from .oracle import oracle_dirty
from .service import certify_quantity, input_digest, prepare, result_digest
from .terms import BUSINESS_DAY_RULES


def random_request(rng: random.Random) -> dict[str, Any]:
    freq = rng.choice([1, 2, 2, 2, 4, 12])
    ctype = rng.choices(["fixed", "zero", "step_up"], weights=[70, 12, 18])[0]
    issue = date(rng.randint(1998, 2034), rng.randint(1, 12), rng.randint(1, 28))
    months = rng.randint(max(6, 12 // freq * 2), 12 * 30)
    maturity = add_months(issue, months, issue.day if rng.random() < 0.5 else rng.randint(1, 31), False)
    if maturity <= issue:
        maturity = add_months(issue, 24, issue.day, False)
    terms: dict[str, Any] = {
        "face_value": rng.choice(["100", "1000", "100000", "1000000", "12500.50"]),
        "issue_date": issue.isoformat(),
        "maturity_date": maturity.isoformat(),
        "frequency": freq,
        "day_count": rng.choice(list(DayCount)).value,
        "business_day": rng.choice(BUSINESS_DAY_RULES),
        "calendar": rng.choice(["WEEKENDS_ONLY", "IN_SAMPLE_FIXED"]),
        "eom": rng.random() < 0.3,
        "ex_coupon_days": rng.choice([0, 0, 0, 7, 15]),
        "redemption_pct": rng.choice(["100", "100", "100", "102.5", "95"]),
    }
    rate = f"{rng.uniform(0, 20):.{rng.choice([2, 3, 4])}f}"
    if ctype == "zero":
        terms["coupon"] = {"type": "zero"}
    elif ctype == "fixed":
        terms["coupon"] = {"type": "fixed", "rate_pct": rate}
    else:
        mid = add_months(issue, rng.randint(1, max(1, months - 1)), issue.day, False)
        terms["coupon"] = {
            "type": "step_up",
            "steps": [
                {"from": issue.isoformat(), "rate_pct": rate},
                {"from": mid.isoformat(), "rate_pct": f"{rng.uniform(0, 20):.2f}"},
            ],
        }
    span = (maturity - issue).days
    settle = date.fromordinal(issue.toordinal() + rng.randint(0, max(0, span - 1)))
    return {
        "terms": terms,
        "settlement": settle.isoformat(),
        "settlement_policy": "roll_following",
        "yield_pct": f"{rng.uniform(-2, 25):.{rng.choice([2, 3, 4, 6])}f}",
        "compounding": rng.choice(["periodic", "periodic", 1, 2, 4, 12]),
        # high decimal places push results onto rounding boundaries, exercising the interval tier
        "dp_amount": rng.choice([2, 2, 2, 8, 10]),
        "dp_per100": rng.choice([4, 4, 4, 9, 10]),
    }


def audit_one(req: dict[str, Any]) -> dict[str, Any]:
    """Audit a single request; returns a dict with ``status`` and details."""
    try:
        prep = prepare(req)
    except BondCertError as exc:
        return {"status": "REJECTED", "code": exc.code}
    y = prep.y
    assert y is not None
    ctx = prep.ctx
    k = Fraction(100) / ctx.face
    q = dirty_quantity(ctx, y, prep.m)
    cert = certify_quantity(q, ctx, prep.dp_amt, prep.dp_100)

    mp_dirty = oracle_dirty(ctx, y, prep.m)
    from .oracle import oracle_units

    pairs = [
        (oracle_units(ctx, y, prep.m, prep.dp_amt), cert.dirty_amt.units),
        (oracle_units(ctx, y, prep.m, prep.dp_amt, shift=-ctx.accrued), cert.clean_amt.units),
        (oracle_units(ctx, y, prep.m, prep.dp_100, scale=k), cert.dirty_100.units),
        (oracle_units(ctx, y, prep.m, prep.dp_100, shift=-ctx.accrued, scale=k), cert.clean_100.units),
    ]
    status = "AGREE"
    for ou, ours in pairs:
        if ou is None:
            status = "INCONCLUSIVE" if status == "AGREE" else status
        elif ou != ours:
            status = "DISAGREE"

    out: dict[str, Any] = {"status": status, "tier": cert.tier()}
    true_val = float(mp_dirty)
    if q.exact is None and q.b > 0:
        out["error_ratio"] = abs(q.c - true_val) / q.b
    else:
        out["error_ratio"] = 0.0

    # invariant: clean + accrued == dirty (float bound)
    clean_q = q.shift(-ctx.accrued)
    out["clean_plus_accrued_ok"] = abs((clean_q.c + float(ctx.accrued)) - q.c) <= 4 * (q.b + clean_q.b) + 1e-12 * abs(q.c)

    # invariant: price strictly decreasing in yield (bump 1 bp), only where float resolves it
    y_hi = y + Fraction(1, 10000)
    if y_hi < 5:
        big_l_hi = log_discount_per_period(y_hi, prep.m, ctx.frequency)
        p_hi, b_hi = price_float(ctx.cf_float, ctx.e_float, big_l_hi)
        out["monotone_ok"] = (p_hi + b_hi) < (q.c - q.b) or q.c < 1e-9
    else:
        out["monotone_ok"] = True

    # determinism: identical certificate on re-pricing
    cert2 = certify_quantity(dirty_quantity(ctx, y, prep.m), ctx, prep.dp_amt, prep.dp_100)
    out["deterministic"] = (input_digest(prep, y), result_digest(cert)) == (input_digest(prep, y), result_digest(cert2))
    return out


def run_audit(n: int, seed: int = 20260606) -> dict[str, Any]:
    rng = random.Random(seed)
    started = time.perf_counter()
    counts = {"AGREE": 0, "DISAGREE": 0, "INCONCLUSIVE": 0, "REJECTED": 0}
    tiers: dict[str, int] = {}
    rejected: dict[str, int] = {}
    max_ratio = 0.0
    invariant_failures: list[dict[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    for i in range(n):
        req = random_request(rng)
        res = audit_one(req)
        counts[res["status"]] += 1
        if res["status"] == "REJECTED":
            rejected[res["code"]] = rejected.get(res["code"], 0) + 1
            continue
        tiers[res["tier"]] = tiers.get(res["tier"], 0) + 1
        max_ratio = max(max_ratio, res["error_ratio"])
        if res["status"] == "DISAGREE" and len(disagreements) < 5:
            disagreements.append({"index": i, "request": req})
        for key in ("clean_plus_accrued_ok", "monotone_ok", "deterministic"):
            if not res[key] and len(invariant_failures) < 5:
                invariant_failures.append({"index": i, "invariant": key, "request": req})
    elapsed = time.perf_counter() - started
    priced = n - counts["REJECTED"]
    return {
        "requested": n,
        "priced": priced,
        "seed": seed,
        "agree": counts["AGREE"],
        "disagree": counts["DISAGREE"],
        "inconclusive": counts["INCONCLUSIVE"],
        "rejected_invalid_input": counts["REJECTED"],
        "rejected_by_code": rejected,
        "tiers": tiers,
        "escalation_rate": (tiers.get("INTERVAL", 0) + tiers.get("UNRESOLVED", 0)) / max(priced, 1),
        "max_error_ratio": max_ratio,
        "bound_holds": max_ratio < 1.0,
        "invariant_failures": invariant_failures,
        "disagreements": disagreements,
        "seconds": elapsed,
        "pass": counts["DISAGREE"] == 0 and not invariant_failures and max_ratio < 1.0 and not tiers.get("UNRESOLVED"),
    }
