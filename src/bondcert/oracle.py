"""Independent 80-digit reference ("oracle").

The oracle shares only the *schedule* with the kernel. It prices with a different formula path
(direct ``base ** (-exponent)`` in 80-digit arithmetic, versus the kernel's ``exp(-e * log1p)``
float path with interval escalation) and rounds with its own logic. The self-audit and the test
suite require the kernel's certified, rounded results to equal the oracle's, bit for bit.
"""

from __future__ import annotations

import math
import threading
from fractions import Fraction
from typing import Any

from .schedule import SettleContext

_TLS = threading.local()
DPS = 80


def _mp() -> Any:
    ctx = getattr(_TLS, "ctx", None)
    if ctx is None:
        from mpmath.ctx_mp import MPContext

        ctx = MPContext()
        ctx.dps = DPS
        _TLS.ctx = ctx
    return ctx


def oracle_dirty(ctx: SettleContext, y: Fraction, m: int) -> Any:
    """Dirty price as an 80-digit mpf: sum cf * (1 + y/m) ** (-(m/f) * e)."""
    mp = _mp()
    f = ctx.frequency
    base = 1 + mp.mpf(y.numerator) / mp.mpf(y.denominator) / m
    total = mp.mpf(0)
    for cf, e in zip(ctx.cf_exact, ctx.e_exact, strict=True):
        expo = mp.mpf(m * e.numerator) / mp.mpf(f * e.denominator)
        total += mp.mpf(cf.numerator) / mp.mpf(cf.denominator) * mp.power(base, -expo)
    return total


def oracle_round(value, dp: int):  # type: ignore[no-untyped-def]
    """HALF_UP units of 10**-dp, or ``None`` if the value is within 1e-50 of a rounding boundary."""
    mp = _mp()
    scaled = value * mp.mpf(10) ** dp
    fl = mp.floor(scaled)
    dist = abs((scaled - fl) - mp.mpf("0.5"))
    if dist < mp.mpf(10) ** -50:
        return None
    return int(mp.floor(scaled + mp.mpf("0.5")))


def _oracle_exact(ctx: SettleContext, y: Fraction, m: int) -> Fraction | None:
    """The dirty price as an exact rational, when every exponent (m/f)*e is an integer.

    Written independently of ``kernel.exact_dirty``: it is only consulted when the 80-digit value
    sits on a rounding boundary, where only exact arithmetic can decide a HALF_UP tie.
    """
    if y == 0:  # base 1: every discount factor is exactly 1, whatever the exponent
        return sum(ctx.cf_exact, Fraction(0))
    base = 1 + y / m
    total = Fraction(0)
    for cf, e in zip(ctx.cf_exact, ctx.e_exact, strict=True):
        expo = e * m / ctx.frequency
        if expo.denominator != 1:
            return None
        total += cf * base ** (-int(expo))
    return total


def _half_up_exact(x: Fraction, dp: int) -> int:
    scaled = x * 10**dp
    units = int((2 * abs(scaled.numerator) + scaled.denominator) // (2 * scaled.denominator))
    return units if scaled >= 0 else -units


def oracle_units(ctx: SettleContext, y: Fraction, m: int, dp: int, shift: Fraction = Fraction(0),
                 scale: Fraction = Fraction(1)) -> int | None:
    """Rounded units of ``(dirty + shift) * scale`` computed by the oracle.

    ``None`` means INCONCLUSIVE: the value lies within 1e-50 of a rounding boundary and is not an
    exactly computable rational (never a crash, never a guess).
    """
    mp = _mp()
    val = (oracle_dirty(ctx, y, m) + mp.mpf(shift.numerator) / mp.mpf(shift.denominator)) * (
        mp.mpf(scale.numerator) / mp.mpf(scale.denominator)
    )
    if not math.isfinite(float(val)):
        return None
    units = oracle_round(val, dp)
    if units is not None:
        return int(units)
    exact = _oracle_exact(ctx, y, m)
    if exact is None:
        return None
    return _half_up_exact((exact + shift) * scale, dp)
