"""Pricing kernel.

Dirty price of a bond with cash flows ``cf_k`` at discount exponents ``e_k`` (in coupon-grid
periods, measured from the settlement date) and annual yield ``y`` compounded ``m`` times a year
with ``f`` coupon periods a year:

        P(y) = sum_k cf_k * (1 + y/m) ** ( -(m/f) * e_k )  =  sum_k cf_k * exp(-e_k * L),
        L = (m/f) * log1p(y/m)

* ``price_float`` - float64 evaluation with a rigorous absolute error bound (derivation below).
  This is the fast path used for every single request.
* ``price_float_matrix`` - the same formula vectorised over a whole batch (NumPy).
* ``dirty_quantity`` - wraps the float result with an exact value (when it is rational) and an
  interval function so the rounded price can be *proved* correct (see ``certify``).

Error bound. With eps = 2**-53, every cf_k >= 0 (cash flows are non-negative), so no cancellation
occurs in the final sum. Writing x_k = e_k * L:
  * L carries relative error <= 6 eps (conversion of y, log1p, the factor m/f),
  * x_k therefore carries absolute error <= eps * (7 |x_k| + 5),
  * exp (NumPy's SIMD exp is accurate to a few ulp) and the product with cf_k add <= 10 eps relative,
  * the summation adds  1 eps relative for ``math.fsum`` (correctly rounded, ``price_float``), or
    n eps relative for NumPy's pairwise ``np.sum`` over n terms (``price_float_matrix``).
Hence |computed - true| <= 2 * eps * (8 * max|x_k| + 10 + s) * computed with s = 1 (fsum) or
s = n (np.sum); the factor 2 is slack. Dropping the n term matters: for a 100-year monthly bond
(n ~ 1200) it shrinks the bound ~15x and keeps far more requests on the cheap FLOAT tier.
``tests/test_kernel_certify.py`` checks both bounds against a 60-digit reference on thousands of
random inputs and the self-audit reports the worst observed ratio actual/bound.

Underflow guard: the relative bound assumes every term is a normal float. If any positive term
falls below ``_TINY`` (near the subnormal range) the bound is reported as infinite, which forces
the interval tier instead of a wrong proof.
"""

from __future__ import annotations

import math
from fractions import Fraction

import numpy as np

from .certify import EPS, IntervalFn, Quantity, interval_bounds, interval_ctx
from .errors import ValidationError
from .schedule import SettleContext

_TINY = 1e-280


def log_discount_per_period(y: Fraction, m: int, f: int) -> float:
    """L = (m/f) * log1p(y/m) in float64."""
    r = float(y / m)
    if not r > -1.0:
        raise ValidationError("yield/compounding makes the periodic rate <= -100 %", field="yield_pct")
    return (m / f) * math.log1p(r)


def float_error_factor(x_abs_max: float, n: int) -> float:
    """Relative error bound factor for an n-term summation (see module docstring)."""
    return 2.0 * EPS * (8.0 * x_abs_max + 10.0 + n)


def price_float(cf: np.ndarray, e: np.ndarray, L: float) -> tuple[float, float]:
    """(price, absolute error bound) for one bond, summed with correctly rounded ``math.fsum``."""
    x = e * L
    terms = cf * np.exp(-x)
    price = math.fsum(terms.tolist())
    if not math.isfinite(price) or bool(np.any((terms < _TINY) & (cf > 0))):
        return price, math.inf
    bound = float_error_factor(float(np.max(np.abs(x))), 1) * price
    return price, bound


def price_float_matrix(cf: np.ndarray, e: np.ndarray, L: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Vectorised over a batch. cf, e: (B, K) padded with cf = 0; L: (B,). Returns (price, bound)."""
    x = e * L[:, None]
    terms = cf * np.exp(-x)
    price = np.sum(terms, axis=1)
    k = cf.shape[1]
    bound = 2.0 * EPS * (8.0 * np.max(np.abs(x), axis=1) + 10.0 + k) * price
    unsafe = np.any((terms < _TINY) & (cf > 0), axis=1) | ~np.isfinite(price)
    bound = np.where(unsafe, np.inf, bound)
    return price, bound


def exact_dirty(ctx: SettleContext, y: Fraction, m: int) -> Fraction | None:
    """Exact rational dirty price when it exists (y = 0, or every exponent (m/f) e_k is integral)."""
    f = ctx.frequency
    if y == 0:
        return sum(ctx.cf_exact, Fraction(0))
    if (Fraction(m, f) * ctx.frac).denominator != 1 and any(e != 0 for e in ctx.e_exact):
        return None  # fractional exponents: the price is irrational in general
    base = 1 + y / m
    total = Fraction(0)
    for cf, e in zip(ctx.cf_exact, ctx.e_exact, strict=True):
        expo = Fraction(m, f) * e
        if expo.denominator != 1:
            return None
        total += cf / (base ** int(expo))
    return total


def _floor_scaled(x: Fraction, bits: int) -> int:
    """floor(x * 2**bits) for x >= 0, exactly."""
    return (x.numerator << bits) // x.denominator


def _ceil_scaled(x: Fraction, bits: int) -> int:
    """ceil(x * 2**bits) for x >= 0, exactly."""
    return -((-x.numerator << bits) // x.denominator)


def interval_fn(ctx: SettleContext, y: Fraction, m: int) -> IntervalFn:
    """``bits -> (lo, hi)`` enclosing the true dirty price, memoised per precision.

    A certified response rounds up to six derived quantities (dirty / clean, amount / per-100); all
    of them are affine images of the same enclosure, so it is computed once per precision only.

    Formulation. Every positive exponent has the form ``e_k = n_k - frac`` with an integer ``n_k``
    (grid periods between settlement and the flow), so
    ``exp(-e_k L) = exp(frac L) * exp(-L) ** n_k``: only two transcendental values per bond. They are
    enclosed with mpmath interval arithmetic (outward rounded); everything else is done in exact
    integer fixed point with ``bits`` fractional bits, lower endpoints rounded DOWN and upper
    endpoints rounded UP. Every quantity involved (cash flows, exponentials, partial products and
    sums) is non-negative, so products and sums are monotone in each argument and the endpoint
    computations are a rigorous enclosure. The width grows by about one unit of 2**-bits per
    operation, which Ziv escalation (64 -> 4096 bits) absorbs. Exponents that do not fit the
    pattern are enclosed directly with an interval ``exp``.
    """
    f = ctx.frequency
    cf_exact, e_exact, frac = ctx.cf_exact, ctx.e_exact, ctx.frac
    memo: dict[int, tuple[Fraction, Fraction]] = {}

    def fn(bits: int) -> tuple[Fraction, Fraction]:
        hit = memo.get(bits)
        if hit is not None:
            return hit
        c = interval_ctx()
        c.prec = bits + 32  # guard bits for the transcendental enclosures

        def scaled(iv: object) -> tuple[int, int]:
            lo, hi = interval_bounds(iv)
            return _floor_scaled(max(lo, Fraction(0)), bits), _ceil_scaled(max(hi, Fraction(0)), bits)

        yi = c.mpf(y.numerator) / c.mpf(y.denominator)
        big_l = c.log(1 + yi / m) * c.mpf(m) / c.mpf(f)
        head_lo, head_hi = scaled(c.exp(c.mpf(frac.numerator) / c.mpf(frac.denominator) * big_l))
        step_iv = c.exp(-big_l)
        step_lo, step_hi = scaled(step_iv)
        one = 1 << bits
        pow_lo, pow_hi, pow_n = one, one, 0  # [pow_lo, pow_hi] / 2**bits encloses exp(-L) ** pow_n
        tot_lo = tot_hi = 0
        for cf, e in zip(cf_exact, e_exact, strict=True):
            cf_lo, cf_hi = _floor_scaled(cf, bits), _ceil_scaled(cf, bits)
            if e == 0:
                tot_lo += cf_lo
                tot_hi += cf_hi
                continue
            n = e + frac
            if n.denominator == 1 and int(n) >= pow_n:
                gap = int(n) - pow_n
                if gap == 1:
                    g_lo, g_hi = step_lo, step_hi
                else:
                    g_lo, g_hi = scaled(c.power(step_iv, gap))
                pow_lo = (pow_lo * g_lo) >> bits
                pow_hi = -((-pow_hi * g_hi) >> bits)
                pow_n = int(n)
                d_lo = (head_lo * pow_lo) >> bits
                d_hi = -((-head_hi * pow_hi) >> bits)
            else:  # not of the form integer - frac: enclose this discount factor directly
                d_lo, d_hi = scaled(c.exp(-(c.mpf(e.numerator) / c.mpf(e.denominator) * big_l)))
            tot_lo += (cf_lo * d_lo) >> bits
            tot_hi += -((-cf_hi * d_hi) >> bits)
        memo[bits] = got = (Fraction(tot_lo, one), Fraction(tot_hi, one))
        return got

    return fn


def dirty_quantity(ctx: SettleContext, y: Fraction, m: int) -> Quantity:
    """Dirty price at yield ``y`` (decimal fraction) compounded ``m`` times a year."""
    exact = exact_dirty(ctx, y, m)
    if exact is not None:
        return Quantity.from_exact(exact)
    L = log_discount_per_period(y, m, ctx.frequency)
    c, b = price_float(ctx.cf_float, ctx.e_float, L)
    return Quantity(c, b, interval_fn(ctx, y, m), None)
