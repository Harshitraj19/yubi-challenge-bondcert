"""Certified rounding.

A ``Quantity`` is a number the engine has computed together with the means to PROVE its rounding:

1. a float64 value with a rigorous a-priori absolute error bound (cheap, used for ~all results),
2. optionally an exact ``Fraction`` (when the true value is rational and computable exactly), and
3. an interval function ``bits -> (lo, hi)`` that returns exact-rational endpoints of an interval
   guaranteed to contain the true value (mpmath interval arithmetic, outward rounded).

``Quantity.certify(dp)`` rounds HALF_UP to ``dp`` decimals and returns the result together with
the *tier* of evidence that was needed:

* ``EXACT``      - true value is a rational computed exactly (no rounding error anywhere)
* ``FLOAT``      - the float64 value was farther from every rounding boundary than its error bound
* ``INTERVAL``   - the float bound straddled a boundary; interval arithmetic at ``bits`` precision
                   proved the rounding (this is Ziv's adaptive-precision strategy)
* ``UNRESOLVED`` - even 4096-bit intervals straddle a boundary (an exact tie of an irrational
                   expression cannot occur; this tier exists so that the engine fails closed)
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any

EPS = 2.0**-53
PRECISIONS = (64, 128, 256, 512, 1024, 2048, 4096)

IntervalFn = Callable[[int], tuple[Fraction, Fraction]]

_TLS = threading.local()


def interval_ctx() -> Any:
    """Thread-local mpmath interval context (the module-level `iv` is not thread safe)."""
    ctx = getattr(_TLS, "ctx", None)
    if ctx is None:
        from mpmath.ctx_iv import MPIntervalContext

        ctx = MPIntervalContext()
        _TLS.ctx = ctx
    return ctx


def mpf_to_fraction(x) -> Fraction:  # type: ignore[no-untyped-def]
    """Exact Fraction value of an mpmath interval endpoint (an `ivmpf` degenerate or `mpf`)."""
    from mpmath.libmp import to_rational

    raw = x._mpi_[0] if hasattr(x, "_mpi_") else x._mpf_
    p, q = to_rational(raw)
    return Fraction(p, q)


def interval_bounds(x) -> tuple[Fraction, Fraction]:  # type: ignore[no-untyped-def]
    from mpmath.libmp import to_rational

    a, b = x._mpi_
    pa, qa = to_rational(a)
    pb, qb = to_rational(b)
    return Fraction(pa, qa), Fraction(pb, qb)


def round_half_up(x: Fraction, dp: int) -> int:
    """HALF_UP (away from zero on exact ties) of x * 10**dp, exact."""
    scaled = x * (10**dp)
    if scaled >= 0:
        return int(math.floor(scaled + Fraction(1, 2)))
    return -int(math.floor(-scaled + Fraction(1, 2)))


@dataclass(frozen=True)
class Rounded:
    units: int  # value in units of 10**-dp
    dp: int
    tier: str
    bits: int | None = None

    def decimal(self) -> Decimal:
        return Decimal(self.units).scaleb(-self.dp)

    def text(self) -> str:
        return f"{self.decimal():.{self.dp}f}"


TIER_ORDER = {"EXACT": 0, "FLOAT": 1, "INTERVAL": 2, "UNRESOLVED": 3}


def worst_tier(tiers: list[str]) -> str:
    return max(tiers, key=lambda t: TIER_ORDER[t]) if tiers else "EXACT"


@dataclass(frozen=True)
class Quantity:
    c: float  # float64 center
    b: float  # rigorous absolute error bound on c
    interval: IntervalFn | None
    exact: Fraction | None

    @staticmethod
    def from_exact(x: Fraction) -> Quantity:
        c = float(x)
        return Quantity(c, 0.0, None, x)

    def shift(self, a: Fraction) -> Quantity:
        """self + a for an exact Fraction a."""
        fa = float(a)
        c = self.c + fa
        b = self.b + 2 * EPS * (abs(self.c) + abs(fa) + abs(c)) + EPS * abs(fa)
        inner = self.interval
        interval = (lambda bits: _shift_pair(inner(bits), a)) if inner is not None else None  # type: ignore[misc]
        exact = self.exact + a if self.exact is not None else None
        return Quantity(c, b, interval, exact)

    def scale(self, k: Fraction) -> Quantity:
        """self * k for an exact positive Fraction k."""
        fk = float(k)
        c = self.c * fk
        b = self.b * fk * (1 + 2 * EPS) + 3 * EPS * abs(c) + EPS * abs(self.c * fk)
        inner = self.interval
        interval = (lambda bits: _scale_pair(inner(bits), k)) if inner is not None else None  # type: ignore[misc]
        exact = self.exact * k if self.exact is not None else None
        return Quantity(c, b, interval, exact)

    def certify(self, dp: int) -> Rounded:
        if self.exact is not None:
            return Rounded(round_half_up(self.exact, dp), dp, "EXACT")
        scale = 10.0**dp
        x = self.c * scale
        err = (self.b + 3 * EPS * abs(self.c)) * scale + 3 * EPS * abs(x)
        if math.isfinite(x) and abs(x) < 2.0**50:
            fl = math.floor(x)
            dist = abs((x - fl) - 0.5)
            if dist > err:
                return Rounded(math.floor(x + 0.5), dp, "FLOAT")
        if self.interval is None:
            return Rounded(math.floor(x + 0.5) if math.isfinite(x) else 0, dp, "UNRESOLVED")
        mid = 0
        for bits in PRECISIONS:
            lo, hi = self.interval(bits)
            kl, kh = round_half_up(lo, dp), round_half_up(hi, dp)
            if kl == kh:
                return Rounded(kl, dp, "INTERVAL", bits)
            mid = round_half_up((lo + hi) / 2, dp)
        return Rounded(mid, dp, "UNRESOLVED", PRECISIONS[-1])

    def enclosure_float(self) -> tuple[float, float]:
        return self.c - self.b, self.c + self.b


def _shift_pair(p: tuple[Fraction, Fraction], a: Fraction) -> tuple[Fraction, Fraction]:
    return p[0] + a, p[1] + a


def _scale_pair(p: tuple[Fraction, Fraction], k: Fraction) -> tuple[Fraction, Fraction]:
    return p[0] * k, p[1] * k
