"""Small shared helpers: exact number parsing, dates, canonical JSON, hashing."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date
from fractions import Fraction
from typing import Any

from .errors import ValidationError

# Strict decimal grammar. `Fraction("1e999999999")` would try to build 10**999999999 and hang the
# process (found by the adversarial test-suite), so the exponent and digit counts are bounded
# BEFORE any arithmetic happens.
_DECIMAL = re.compile(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,40})?(?:[eE][+-]?[0-9]{1,2})?")  # ASCII digits only
_MAX_ABS_INT = 10**30


def to_frac(value: Any, field: str) -> Fraction:
    """Parse a JSON number or numeric string into an exact Fraction.

    Floats are converted through their shortest repr, so JSON `9.1` means exactly 9.1
    and never 9.0999999999999996447...
    """
    if isinstance(value, bool) or value is None:
        raise ValidationError(f"{field}: expected a number", field=field, value=repr(value))
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        if abs(value) > _MAX_ABS_INT:
            raise ValidationError(f"{field}: number too large", field=field)
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError(f"{field}: must be finite", field=field, value=repr(value))
        return to_frac(repr(value), field)
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 100 or not _DECIMAL.fullmatch(text):
            raise ValidationError(f"{field}: not a valid decimal number", field=field, value=value[:40])
        return Fraction(text)
    raise ValidationError(f"{field}: expected a number or numeric string", field=field, value=repr(value))


def to_date(value: Any, field: str) -> date:
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValidationError(f"{field}: expected an ISO date string YYYY-MM-DD", field=field, value=repr(value))
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValidationError(f"{field}: invalid date, expected YYYY-MM-DD", field=field, value=value) from exc


def frac_str(x: Fraction) -> str:
    """Canonical, lossless text form of a Fraction."""
    return str(x.numerator) if x.denominator == 1 else f"{x.numerator}/{x.denominator}"


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def to_float(value: Any, field: str, lo: float, hi: float) -> float:
    """Bounded finite float from a JSON number or decimal string (never raises a bare TypeError)."""
    x = float(to_frac(value, field))
    if not (math.isfinite(x) and lo <= x <= hi):
        raise ValidationError(f"{field}: must be between {lo} and {hi}", field=field, value=str(value)[:40])
    return x


def to_int(value: Any, field: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field}: must be an integer", field=field, value=str(value)[:40])
    if not lo <= value <= hi:
        raise ValidationError(f"{field}: must be between {lo} and {hi}", field=field, value=value)
    return value
