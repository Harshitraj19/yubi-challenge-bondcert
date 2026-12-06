"""Yield-to-price inversion with a certified bracket.

P(y) is strictly decreasing and convex in y for non-negative cash flows, so the root is unique.
We run a bisection-safeguarded Newton iteration in float64, then *prove* a bracket
``[y - d, y + d]`` with  P(y - d) >= target >= P(y + d)  using the rigorous float error bound
of the pricing kernel. The reported bracket width is part of the result, not an afterthought.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

import numpy as np

from .certify import EPS
from .errors import SolverError
from .kernel import float_error_factor
from .schedule import SettleContext

Y_LO = -0.5
Y_HI = 5.0


def _eval(ctx: SettleContext, y: float, m: int) -> tuple[float, float, float]:
    """(price, dP/dy, error bound) at float yield y."""
    f = ctx.frequency
    big_l = (m / f) * math.log1p(y / m)
    x = ctx.e_float * big_l
    w = ctx.cf_float * np.exp(-x)
    p = float(w.sum())
    slope = -float((ctx.e_float * w).sum()) / (f * (1.0 + y / m))
    bound = float_error_factor(float(np.max(np.abs(x))), ctx.cf_float.size) * p
    return p, slope, bound


@dataclass(frozen=True)
class YieldResult:
    y: float  # decimal fraction
    lo: float
    hi: float
    iterations: int


def solve_yield(ctx: SettleContext, target: float, m: int) -> YieldResult:
    """Annual yield (decimal fraction) at which the dirty price equals ``target``."""
    if not (target > 0 and math.isfinite(target)):
        raise SolverError("target price must be positive and finite", target=target)
    p_lo, _, _ = _eval(ctx, Y_LO, m)
    p_hi, _, _ = _eval(ctx, Y_HI, m)
    if not p_hi <= target <= p_lo:
        raise SolverError(
            "price is not attainable for yields in [-50 %, 500 %]",
            target=target,
            price_at_500pct=p_hi,
            price_at_minus_50pct=p_lo,
        )
    lo, hi = Y_LO, Y_HI
    y = 0.08
    iterations = 0
    for iterations in range(1, 201):  # noqa: B007  (the final count is reported in the certificate)
        p, slope, _ = _eval(ctx, y, m)
        err = p - target
        if err > 0:
            lo = y
        else:
            hi = y
        if abs(err) <= 4e-16 * target:
            break
        y_new = y - err / slope if slope != 0 else 0.5 * (lo + hi)
        if not (lo < y_new < hi):
            y_new = 0.5 * (lo + hi)
        if abs(y_new - y) <= 1e-17 * max(1.0, abs(y)):
            y = y_new
            break
        y = y_new
    return _certify_bracket(ctx, y, target, m, iterations)


def _certify_bracket(ctx: SettleContext, y: float, target: float, m: int, iterations: int) -> YieldResult:
    margin = 4 * EPS * target
    delta = 1e-13 * max(1.0, abs(y))
    for _ in range(10):
        lo_y = max(y - delta, Y_LO)
        hi_y = min(y + delta, Y_HI)
        p_lo, _, b_lo = _eval(ctx, lo_y, m)
        p_hi, _, b_hi = _eval(ctx, hi_y, m)
        if p_lo - b_lo >= target + margin and p_hi + b_hi <= target - margin:
            return YieldResult(y, lo_y, hi_y, iterations)
        delta *= 10.0
    raise SolverError("could not certify a yield bracket", y=y, target=target)


def to_fraction(y: float) -> Fraction:
    return Fraction(y)
