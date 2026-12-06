"""Service layer: request -> certified result.

Request shape (JSON)::

    {
      "terms": { ... term sheet, see terms.py ... },
      "settlement": "2026-12-07",
      "yield_pct": "9.10"                      # price from yield, OR
      "price": {"clean_per100": "98.5"},       # yield from price (dirty_per100 / clean_amount / dirty_amount too)
      "compounding": "periodic" | 1 | 2 | 4 | 12,
      "settlement_policy": "strict" | "roll_following",
      "dp_amount": 2, "dp_per100": 4
    }

Every response carries a *certificate*: the engine version, SHA-256 digests of the normalised input
and of the rounded result, the evidence tier that proved the rounding, the float error bound, the
conventions applied, warnings, and (optionally) an agreement check against the independent
80-digit oracle.
"""

from __future__ import annotations

import contextlib
import copy
import math
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

import numpy as np

from . import ENGINE_ID
from .certify import Quantity, Rounded, worst_tier
from .errors import BondCertError, DeadlineError, ValidationError
from .kernel import (
    dirty_quantity,
    exact_dirty,
    log_discount_per_period,
    price_float,
    price_float_matrix,
)
from .oracle import oracle_units
from .risk import risk_metrics
from .schedule import Schedule, SettleContext, get_schedule, terms_hash
from .solver import solve_yield
from .terms import TermSheet, parse_compounding, parse_terms, parse_yield_pct
from .util import canonical_json, frac_str, sha256_hex, to_date, to_float, to_frac, to_int

MAX_BATCH = 20000
BATCH_BUDGET_S = 120.0  # wall-clock budget of one HTTP batch; later items fail closed with a typed error
Z_SPREAD_BP_LIMITS = (-10_000.0, 200_000.0)


@dataclass
class Prepared:
    terms: TermSheet
    schedule: Schedule
    ctx: SettleContext
    settle: date
    y: Fraction | None
    m: int
    dp_amt: int
    dp_100: int
    warnings: list[str] = field(default_factory=list)
    price_spec: dict[str, str] | None = None
    raw_yield_text: str | None = None


def _dp(value: Any, field_name: str, default: int, lo: int = 0, hi: int = 10) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValidationError(f"{field_name} must be an integer in [{lo}, {hi}]", field=field_name)
    return value


def prepare(req: Any, *, require_pricing_input: bool = True) -> Prepared:
    if not isinstance(req, dict):
        raise ValidationError("request must be a JSON object")
    terms = parse_terms(req.get("terms"))
    sched = get_schedule(terms)
    settle = to_date(req.get("settlement"), "settlement")
    policy = str(req.get("settlement_policy", "strict")).lower()
    if policy not in ("strict", "roll_following"):
        raise ValidationError("settlement_policy must be strict or roll_following", field="settlement_policy")
    warnings: list[str] = []
    if not terms.calendar.is_business_day(settle):
        nxt = terms.calendar.following(settle)
        if policy == "strict":
            raise ValidationError(
                f"settlement {settle.isoformat()} is not a business day; next business day is {nxt.isoformat()} "
                "(use settlement_policy=roll_following to roll automatically)",
                field="settlement",
                next_business_day=nxt.isoformat(),
            )
        warnings.append(f"settlement rolled forward from {settle.isoformat()} to {nxt.isoformat()}")
        settle = nxt
    ctx = sched.context(settle)
    m = parse_compounding(req.get("compounding"), terms.frequency)
    dp_amt = _dp(req.get("dp_amount"), "dp_amount", 2)
    dp_100 = _dp(req.get("dp_per100"), "dp_per100", 4)
    y: Fraction | None = None
    spec: dict[str, str] | None = None
    raw_y: str | None = None
    if req.get("yield_pct") is not None:
        y = parse_yield_pct(req["yield_pct"])
        raw_y = str(req["yield_pct"])
    elif isinstance(req.get("price"), dict):
        spec = {str(k): str(v) for k, v in req["price"].items()}
    elif require_pricing_input:
        raise ValidationError("provide either yield_pct or price", field="yield_pct")
    return Prepared(terms, sched, ctx, settle, y, m, dp_amt, dp_100, warnings, spec, raw_y)


# ------------------------------------------------------------------------------------ helpers
def _target_dirty_amount(prep: Prepared) -> Fraction:
    assert prep.price_spec is not None
    spec = prep.price_spec
    keys = [k for k in ("clean_per100", "dirty_per100", "clean_amount", "dirty_amount") if k in spec]
    if len(keys) != 1:
        raise ValidationError(
            "price must contain exactly one of clean_per100, dirty_per100, clean_amount, dirty_amount",
            field="price",
        )
    key = keys[0]
    val = to_frac(spec[key], f"price.{key}")
    if val <= 0:
        raise ValidationError("price must be positive", field=f"price.{key}")
    amount = val * prep.terms.face / 100 if key.endswith("per100") else val
    return amount + prep.ctx.accrued if key.startswith("clean") else amount


def resolve_yield(prep: Prepared) -> tuple[Fraction, dict[str, Any] | None]:
    """Yield (exact Fraction) to price at, plus solver details when it was solved from a price."""
    if prep.y is not None:
        return prep.y, None
    target = _target_dirty_amount(prep)
    res = solve_yield(prep.ctx, float(target), prep.m)
    y = Fraction(res.y)
    info = {
        "yield_pct": f"{Decimal(res.y * 100):.6f}",
        "bracket_pct": [f"{Decimal(res.lo * 100):.12f}", f"{Decimal(res.hi * 100):.12f}"],
        "bracket_proven": "P(lo) >= target >= P(hi) by the float error bound",
        "iterations": res.iterations,
        "target_dirty_amount": f"{Decimal(target.numerator) / Decimal(target.denominator):.6f}",
    }
    return y, info


def _fmt(x: Rounded) -> str:
    return x.text()


@dataclass
class Certified:
    dirty_amt: Rounded
    accrued_amt: Rounded
    clean_amt: Rounded
    dirty_100: Rounded
    accrued_100: Rounded
    clean_100: Rounded
    rel_bound: float | None
    quantity: Quantity

    def rounded(self) -> list[Rounded]:
        return [self.dirty_amt, self.accrued_amt, self.clean_amt, self.dirty_100, self.accrued_100, self.clean_100]

    def tier(self) -> str:
        return worst_tier([r.tier for r in self.rounded()])

    def bits(self) -> int | None:
        bits = [r.bits for r in self.rounded() if r.bits]
        return max(bits) if bits else None


def certify_quantity(q: Quantity, ctx: SettleContext, dp_amt: int, dp_100: int) -> Certified:
    k = Fraction(100) / ctx.face
    acc = ctx.accrued
    clean = q.shift(-acc)
    rel: float | None = 0.0
    if q.c:
        ratio = q.b / abs(q.c)
        rel = ratio if math.isfinite(ratio) else None  # None: no float proof (underflow guard tripped)
    return Certified(
        dirty_amt=q.certify(dp_amt),
        accrued_amt=Quantity.from_exact(acc).certify(dp_amt),
        clean_amt=clean.certify(dp_amt),
        dirty_100=q.scale(k).certify(dp_100),
        accrued_100=Quantity.from_exact(acc * k).certify(dp_100),
        clean_100=clean.scale(k).certify(dp_100),
        rel_bound=rel,
        quantity=q,
    )


def input_digest(prep: Prepared, y: Fraction) -> str:
    body = {
        "terms_sha256": terms_hash(prep.terms),
        "settlement": prep.settle.isoformat(),
        "yield": frac_str(y),
        "compounding": prep.m,
        "dp": [prep.dp_amt, prep.dp_100],
    }
    return sha256_hex(canonical_json(body))


def result_digest(c: Certified) -> str:
    body = {
        "dirty_amount": c.dirty_amt.units,
        "accrued_amount": c.accrued_amt.units,
        "clean_amount": c.clean_amt.units,
        "dirty_per100": c.dirty_100.units,
        "accrued_per100": c.accrued_100.units,
        "clean_per100": c.clean_100.units,
        "dp": [c.dirty_amt.dp, c.dirty_100.dp],
    }
    return sha256_hex(canonical_json(body))


def _certificate(prep: Prepared, y: Fraction, c: Certified, verify: bool) -> dict[str, Any]:
    inp, res = input_digest(prep, y), result_digest(c)
    cert: dict[str, Any] = {
        "certificate_id": "BC-" + sha256_hex(inp + res)[:16].upper(),
        "engine": ENGINE_ID,
        "tier": c.tier(),
        "tier_meaning": {
            "EXACT": "true value is rational and was computed exactly",
            "FLOAT": "float64 value farther from every rounding boundary than its proven error bound",
            "INTERVAL": "float bound straddled a boundary; interval arithmetic proved the rounding",
            "UNRESOLVED": "rounding could not be proven (fails closed)",
        }[c.tier()],
        "interval_bits": c.bits(),
        "float_rel_error_bound": c.rel_bound,
        "input_sha256": inp,
        "result_sha256": res,
        "conventions": {
            "day_count": prep.terms.day_count.value,
            "business_day": prep.terms.business_day,
            "calendar": prep.terms.calendar.name,
            "compounding_per_year": prep.m,
            "coupon_frequency": prep.terms.frequency,
            "rounding": "HALF_UP",
            "ex_coupon_days": prep.terms.ex_coupon_days,
            "discounting": "exponent = grid-period position of cash-flow date minus that of settlement",
        },
        "warnings": list(prep.warnings) + list(prep.ctx.warnings),
    }
    if verify:
        cert["oracle"] = verify_against_oracle(prep, y, c)
    return cert


def verify_against_oracle(prep: Prepared, y: Fraction, c: Certified) -> dict[str, Any]:
    ctx = prep.ctx
    k = Fraction(100) / ctx.face
    checks = {
        "dirty_amount": (oracle_units(ctx, y, prep.m, prep.dp_amt), c.dirty_amt.units),
        "clean_amount": (oracle_units(ctx, y, prep.m, prep.dp_amt, shift=-ctx.accrued), c.clean_amt.units),
        "dirty_per100": (oracle_units(ctx, y, prep.m, prep.dp_100, scale=k), c.dirty_100.units),
        "clean_per100": (oracle_units(ctx, y, prep.m, prep.dp_100, shift=-ctx.accrued, scale=k), c.clean_100.units),
    }
    status = "AGREE"
    for oracle_u, ours in checks.values():
        if oracle_u is None:
            status = "INCONCLUSIVE" if status == "AGREE" else status
        elif oracle_u != ours:
            status = "DISAGREE"
    return {"status": status, "oracle_digits": 80, "formula": "direct power in 80-digit arithmetic"}


# ------------------------------------------------------------------------------------ pricing
def _flow_rows(prep: Prepared, y: Fraction) -> list[dict[str, Any]]:
    ctx = prep.ctx
    big_l = log_discount_per_period(y, prep.m, ctx.frequency)
    rows = []
    for f, e in zip(ctx.live, ctx.live_e, strict=True):
        pv = float(f.amount) * math.exp(-float(e) * big_l)
        rows.append(
            {
                "kind": f.kind,
                "scheduled_date": f.sched.isoformat(),
                "pay_date": f.pay.isoformat(),
                "shifted": f.sched != f.pay,
                "amount": f"{Decimal(f.amount.numerator) / Decimal(f.amount.denominator):.2f}",
                "amount_float": float(f.amount),
                "exponent_periods": float(e),
                "pv_float": pv,
            }
        )
    return rows


def _options_table(prep: Prepared, y: Fraction) -> list[dict[str, Any]]:
    t = prep.terms
    if not t.calls and not t.puts:
        return []
    rows: list[dict[str, Any]] = []
    base_c = certify_quantity(dirty_quantity(prep.ctx, y, prep.m), prep.ctx, prep.dp_amt, prep.dp_100)
    rows.append({"scenario": "maturity", "date": t.maturity.isoformat(), "price_pct": "100",
                 "clean_per100": base_c.clean_100.text()})
    for kind, opts in (("call", t.calls), ("put", t.puts)):
        for opt in opts:
            if opt.on <= prep.settle:
                continue
            flows = prep.schedule.variant_flows(opt.on, opt.price)
            vctx = prep.schedule.context(prep.settle, flows)
            c = certify_quantity(dirty_quantity(vctx, y, prep.m), vctx, prep.dp_amt, prep.dp_100)
            rows.append({"scenario": kind, "date": opt.on.isoformat(),
                         "price_pct": f"{Decimal(opt.price.numerator * 100) / Decimal(opt.price.denominator):.4f}",
                         "clean_per100": c.clean_100.text()})
    return rows


def price(req: Any, *, verify: bool = False) -> dict[str, Any]:
    prep = prepare(req)
    y, solved = resolve_yield(prep)
    q = dirty_quantity(prep.ctx, y, prep.m)
    cert = certify_quantity(q, prep.ctx, prep.dp_amt, prep.dp_100)
    ctx = prep.ctx
    out: dict[str, Any] = {
        "settlement": prep.settle.isoformat(),
        "yield_pct": solved["yield_pct"] if solved else prep.raw_yield_text,
        "prices": {
            "dirty_amount": _fmt(cert.dirty_amt),
            "accrued_amount": _fmt(cert.accrued_amt),
            "clean_amount": _fmt(cert.clean_amt),
            "dirty_per100": _fmt(cert.dirty_100),
            "accrued_per100": _fmt(cert.accrued_100),
            "clean_per100": _fmt(cert.clean_100),
            "currency": prep.terms.currency,
        },
        "accrual": {
            "previous_scheduled_date": ctx.prev_sched.isoformat(),
            "next_scheduled_date": ctx.next_sched.isoformat() if ctx.next_sched else None,
            "period_fraction_elapsed": float(ctx.frac),
            "ex_coupon": ctx.in_ex,
            "days_accrued": (prep.settle - ctx.prev_sched).days,
        },
        "risk": risk_metrics(ctx, y, prep.m),
        "cashflows": _flow_rows(prep, y),
        "options": _options_table(prep, y),
        "certificate": _certificate(prep, y, cert, verify),
    }
    if solved:
        out["solved_yield"] = solved
    return out


def price_prepared_lean(prep: Prepared, y: Fraction, c: float, b: float) -> dict[str, Any]:
    """Lean certified result from an already-computed float price (batch path).

    The vectorised float (pairwise ``np.sum``, bound grows with the padded width) is tried first
    WITHOUT an interval fallback; only if it cannot prove every rounding does the request drop to
    the single-request quantity (tighter ``fsum`` bound, then interval escalation). Either way the
    rounded result is the proven one, so batch and single responses are identical.
    """
    exact = exact_dirty(prep.ctx, y, prep.m)
    if exact is not None:
        cert = certify_quantity(Quantity.from_exact(exact), prep.ctx, prep.dp_amt, prep.dp_100)
    else:
        cert = certify_quantity(Quantity(c, b, None, None), prep.ctx, prep.dp_amt, prep.dp_100)
        if cert.tier() == "UNRESOLVED":
            cert = certify_quantity(dirty_quantity(prep.ctx, y, prep.m), prep.ctx, prep.dp_amt, prep.dp_100)
    inp, res = input_digest(prep, y), result_digest(cert)
    return {
        "dirty_amount": _fmt(cert.dirty_amt),
        "accrued_amount": _fmt(cert.accrued_amt),
        "clean_amount": _fmt(cert.clean_amt),
        "dirty_per100": _fmt(cert.dirty_100),
        "accrued_per100": _fmt(cert.accrued_100),
        "clean_per100": _fmt(cert.clean_100),
        "tier": cert.tier(),
        "certificate_id": "BC-" + sha256_hex(inp + res)[:16].upper(),
    }


def price_batch(reqs: Any, *, detail: bool = False, verify: bool = False,
                budget_s: float | None = None) -> list[dict[str, Any]]:
    """Price a list of requests. Each item gets either a result or its own typed error.

    ``budget_s`` bounds the wall-clock time of the whole batch: once it is spent, every remaining
    item fails closed with ``DEADLINE_EXCEEDED`` (no partial or guessed prices), so a hostile or
    oversized batch cannot pin a worker indefinitely.
    """
    if not isinstance(reqs, list):
        raise ValidationError("batch must be a JSON list of requests")
    if len(reqs) > MAX_BATCH:
        raise ValidationError(f"batch limited to {MAX_BATCH} requests", count=len(reqs))
    deadline = None if budget_s is None else time.monotonic() + budget_s

    def check_deadline() -> None:
        if deadline is not None and time.monotonic() > deadline:
            raise DeadlineError("batch time budget exhausted before this item was priced", budget_s=budget_s)

    results: list[dict[str, Any] | None] = [None] * len(reqs)
    ready: list[tuple[int, Prepared, Fraction]] = []
    for i, r in enumerate(reqs):
        try:
            check_deadline()
            if detail:
                results[i] = price(r, verify=verify)
                continue
            prep = prepare(r)
            if prep.y is None:
                results[i] = price(r, verify=verify)
                continue
            ready.append((i, prep, prep.y))
        except BondCertError as exc:
            results[i] = exc.to_dict()
    if ready:
        kmax = max(p.ctx.cf_float.size for _, p, _ in ready)
        n = len(ready)
        cf = np.zeros((n, kmax))
        e = np.zeros((n, kmax))
        big_l = np.empty(n)
        for row, (_, p, y) in enumerate(ready):
            k = p.ctx.cf_float.size
            cf[row, :k] = p.ctx.cf_float
            e[row, :k] = p.ctx.e_float
            big_l[row] = log_discount_per_period(y, p.m, p.ctx.frequency)
        prices, bounds = price_float_matrix(cf, e, big_l)
        for row, (i, p, y) in enumerate(ready):
            try:
                check_deadline()
                results[i] = price_prepared_lean(p, y, float(prices[row]), float(bounds[row]))
            except BondCertError as exc:
                results[i] = exc.to_dict()
    return [r if r is not None else {"error": {"code": "INTERNAL", "message": "no result"}} for r in results]


# ------------------------------------------------------------------------------------ yield from price
def solve(req: Any) -> dict[str, Any]:
    """Yield from price, including yield-to-call / yield-to-put and yield-to-worst."""
    prep = prepare(req)
    if prep.price_spec is None:
        raise ValidationError("price is required to solve for a yield", field="price")
    target = _target_dirty_amount(prep)
    base = solve_yield(prep.ctx, float(target), prep.m)
    t = prep.terms
    scenarios = [{"scenario": "maturity", "date": t.maturity.isoformat(), "yield_pct": f"{Decimal(base.y * 100):.6f}",
                  "bracket_pct": [f"{Decimal(base.lo * 100):.10f}", f"{Decimal(base.hi * 100):.10f}"]}]
    worst = base.y
    for kind, opts in (("call", t.calls), ("put", t.puts)):
        for opt in opts:
            if opt.on <= prep.settle:
                continue
            vctx = prep.schedule.context(prep.settle, prep.schedule.variant_flows(opt.on, opt.price))
            try:
                r = solve_yield(vctx, float(target), prep.m)
            except BondCertError as exc:
                scenarios.append({"scenario": kind, "date": opt.on.isoformat(), "error": exc.message})
                continue
            scenarios.append({"scenario": kind, "date": opt.on.isoformat(), "yield_pct": f"{Decimal(r.y * 100):.6f}",
                              "bracket_pct": [f"{Decimal(r.lo * 100):.10f}", f"{Decimal(r.hi * 100):.10f}"]})
            if kind == "call":
                worst = min(worst, r.y)
    out = price({**req, "yield_pct": None, "price": req["price"]})
    out["scenarios"] = scenarios
    # yield-to-worst is taken over the issuer's options (calls) and maturity; a put is the holder's
    # option, so it can only raise the holder's yield and never enters the "worst" case
    out["yield_to_worst_pct"] = f"{Decimal(worst * 100):.6f}"
    return out


# ------------------------------------------------------------------------------------ chart data
def price_yield_curve(req: Any, points: int = 161) -> dict[str, Any]:
    """Dirty/clean price across a yield grid (float64, for charts) around the quoted yield."""
    prep = prepare(req)
    y, _ = resolve_yield(prep)
    y0 = float(y)
    lo = max(-0.45, min(y0, 4.85) - 0.06)
    hi = min(4.99, max(y0, -0.40) + 0.08)
    ys = np.linspace(lo, hi, points)
    f, m = prep.ctx.frequency, prep.m
    big_l = (m / f) * np.log1p(ys / m)
    pv = prep.ctx.cf_float[None, :] * np.exp(-prep.ctx.e_float[None, :] * big_l[:, None])
    dirty = pv.sum(axis=1)
    acc = float(prep.ctx.accrued)
    return {
        "yields_pct": (ys * 100).tolist(),
        "dirty_amount": dirty.tolist(),
        "clean_amount": (dirty - acc).tolist(),
        "at": {"yield_pct": y0 * 100, **risk_metrics(prep.ctx, y, m)},
        "accrued_amount": acc,
        "face": float(prep.terms.face),
    }


def timeline(req: Any, max_points: int = 420) -> dict[str, Any]:
    """Clean / dirty / accrued price over the bond's remaining life at a constant yield."""
    prep = prepare(req)
    y, _ = resolve_yield(prep)
    t = prep.terms
    start = max(prep.settle, t.issue)
    end = max(f.pay for f in prep.schedule.flows) - timedelta(days=1)
    span = max((end - start).days, 1)
    step = max(1, math.ceil(span / max_points))
    face = float(t.face)
    f, m = prep.ctx.frequency, prep.m
    big_l = log_discount_per_period(y, m, f)
    dates: list[str] = []
    dirty: list[float] = []
    clean: list[float] = []
    accrued: list[float] = []
    d = start
    while d <= end:
        day = t.calendar.following(d)
        if dates and day.isoformat() <= dates[-1]:  # a weekend rolled onto a date already sampled
            d += timedelta(days=step)
            continue
        try:
            c = prep.schedule.context(day)
        except BondCertError:
            d += timedelta(days=step)
            continue
        p, _ = price_float(c.cf_float, c.e_float, big_l)
        dates.append(day.isoformat())
        dirty.append(p * 100 / face)
        accrued.append(float(c.accrued) * 100 / face)
        clean.append((p - float(c.accrued)) * 100 / face)
        d += timedelta(days=step)
    return {
        "dates": dates,
        "dirty_per100": dirty,
        "clean_per100": clean,
        "accrued_per100": accrued,
        "coupon_dates": [c.isoformat() for c in prep.schedule.coupon_dates],
        # record dates exist only for bonds with an ex-coupon (record-date) window
        "record_dates": [
            (c - timedelta(days=t.ex_coupon_days)).isoformat() for c in prep.schedule.coupon_dates[:-1]
        ] if t.ex_coupon_days > 0 else [],
        "shifted_payments": [
            {"scheduled": fl.sched.isoformat(), "paid": fl.pay.isoformat()}
            for fl in prep.schedule.flows
            if fl.sched != fl.pay
        ],
        "yield_pct": float(y) * 100,
    }


# ------------------------------------------------------------------------------------ constraint lab
def merge_patch(base: Any, patch: Any) -> Any:
    """RFC 7396 JSON merge patch."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = copy.deepcopy(base) if isinstance(base, dict) else {}
    for k, v in patch.items():
        if v is None:
            result.pop(k, None)
        else:
            result[k] = merge_patch(result.get(k), v)
    return result


def _flatten(prefix: str, obj: Any, out: dict[str, Any]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(f"{prefix}.{k}" if prefix else k, v, out)
    elif isinstance(obj, (int, float, str, bool)) or obj is None:
        out[prefix] = obj


def lab_diff(base_req: Any, patch: Any) -> dict[str, Any]:
    """Re-price under a modified constraint and report exactly what changed."""
    if not isinstance(patch, dict):
        raise ValidationError("patch must be a JSON object (RFC 7396 merge patch)")
    a = price(base_req, verify=True)
    patched = merge_patch(base_req, patch)
    b = price(patched, verify=True)
    fa: dict[str, Any] = {}
    fb: dict[str, Any] = {}
    _flatten("", {"prices": a["prices"], "risk": a["risk"], "accrual": a["accrual"]}, fa)
    _flatten("", {"prices": b["prices"], "risk": b["risk"], "accrual": b["accrual"]}, fb)
    rows = []
    for key in fa:
        va, vb = fa[key], fb.get(key)
        if va == vb:
            continue
        row: dict[str, Any] = {"field": key, "before": va, "after": vb}
        with contextlib.suppress(TypeError, ValueError):
            row["delta"] = float(vb) - float(va)  # type: ignore[arg-type]
        rows.append(row)
    flows_a = [(f["scheduled_date"], f["pay_date"], f["amount"]) for f in a["cashflows"]]
    flows_b = [(f["scheduled_date"], f["pay_date"], f["amount"]) for f in b["cashflows"]]
    return {
        "changed": rows,
        "cashflows_changed": flows_a != flows_b,
        "cashflows_before": a["cashflows"],
        "cashflows_after": b["cashflows"],
        "before": a,
        "after": b,
        "patched_request": patched,
    }


# ------------------------------------------------------------------------------------ curve / Z-spread
def zspread(req: Any) -> dict[str, Any]:
    """Price off a bootstrapped zero curve, or solve the Z-spread that reprices to a quoted price."""
    from .curve import curve_from_request, dirty_from_curve, solve_zspread

    prep = prepare(req, require_pricing_input=False)
    curve = curve_from_request(req.get("curve"))
    ctx = prep.ctx
    solved = False
    if req.get("z_spread_bp") is not None:
        z = to_float(req["z_spread_bp"], "z_spread_bp", *Z_SPREAD_BP_LIMITS) / 10000.0
    elif isinstance(req.get("price"), dict):
        target = _target_dirty_amount(prep)
        z = solve_zspread(ctx, curve, float(target))
        solved = True
    else:
        z = 0.0
    dirty = dirty_from_curve(ctx, curve, z)
    if not math.isfinite(dirty):
        raise ValidationError("curve price is not finite for this Z-spread", field="z_spread_bp")
    acc = float(ctx.accrued)
    face = float(prep.terms.face)
    t = [(f.pay - ctx.settle).days / 365.0 for f in ctx.live]
    dfs = curve.df(np.array(t))
    return {
        "curve": curve.label,
        "tier": "CURVE_FLOAT64 (not interval-certified; validated against an 80-digit reference in tests)",
        "z_spread_bp": z * 10000.0,
        "z_spread_solved_from_price": solved,
        "dirty_per100": dirty * 100 / face,
        "clean_per100": (dirty - acc) * 100 / face,
        "accrued_per100": acc * 100 / face,
        "zero_curve": {"years": curve.times[1:].tolist(), "zero_pct": curve.zero_rates_pct()},
        "cashflows": [
            {"pay_date": f.pay.isoformat(), "amount": float(f.amount), "years": tt, "df": float(d),
             "pv": float(f.amount) * float(d) * math.exp(-z * tt)}
            for f, tt, d in zip(ctx.live, t, dfs, strict=True)
        ],
    }


# ------------------------------------------------------------------------------------ demand
def demand(req: Any) -> dict[str, Any]:
    from . import demand as dm

    if not isinstance(req, dict):
        raise ValidationError("request must be a JSON object")
    if "bids" in req:
        prices, qty = dm.parse_bids(req["bids"])
    else:
        syn = req.get("synthetic") or {}
        if not isinstance(syn, dict):
            raise ValidationError("synthetic must be an object", field="synthetic")
        prices, qty = dm.synthetic_book(
            to_int(syn.get("seed", 7), "synthetic.seed", 0, 2**32 - 1),
            to_int(syn.get("n", 400), "synthetic.n", 10, dm.MAX_BIDS),
            to_float(syn.get("ref_price", 100.0), "synthetic.ref_price", 1e-6, 1e6),
            to_float(syn.get("dispersion", 0.012), "synthetic.dispersion", 1e-6, 0.5),
        )
    size = to_float(req.get("issue_size", float(qty.sum()) * 0.6), "issue_size", 1e-9, 1e18)
    ref = req.get("reference_price")
    result = dm.analyze(
        prices, qty, size,
        to_float(ref, "reference_price", 1e-6, 1e6) if ref is not None else None,
        to_int(req.get("seed", 12345), "seed", 0, 2**32 - 1),
    )
    bond = req.get("bond")
    if bond is not None:
        priced = price(bond)
        result["duration_link"] = dm.link_to_duration(result, priced["risk"]["modified_duration"])
        quote = {**bond, "yield_pct": None, "price": {"clean_per100": f"{result['cutoff_price']:.6f}"}}
        try:
            solved = price(quote)
            result["cutoff_yield_pct"] = solved["solved_yield"]["yield_pct"]
        except BondCertError as exc:
            result["cutoff_yield_error"] = exc.message
    result["model"] = "empirical demand curve from order book; elasticity from log-log fit with bootstrap CI"
    return result
