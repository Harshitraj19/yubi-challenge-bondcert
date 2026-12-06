"""Term-sheet model, parsing and validation.

A term sheet is plain JSON. Everything numeric is parsed into exact ``Fraction`` values, so
``"9.25"`` means exactly 9.25 % and never a binary approximation. Every limit that protects the
engine (tenor, face, rate and yield ranges, flow counts) is enforced here, and violations raise
``ValidationError`` with the offending field - the engine never prices on a guess.

Example
-------
{
  "name": "Sample NCD", "face_value": "100000",
  "issue_date": "2024-03-15", "maturity_date": "2029-03-15",
  "coupon": {"type": "fixed", "rate_pct": "9.25"},
  "frequency": 2, "day_count": "ACT_ACT_SEBI",
  "business_day": "SEBI", "calendar": "IN_SAMPLE_FIXED"
}
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from functools import cached_property
from typing import Any

from .calendar import HolidayCalendar, build_calendar
from .daycount import DayCount
from .errors import ValidationError
from .util import canonical_json, frac_str, sha256_hex, to_date, to_frac

MAX_TENOR_YEARS = 100
MAX_FACE = Fraction(10**12)
MAX_STEPS = 100
MAX_OPTIONS = 100
MAX_AMORT = 200
YIELD_MIN_PCT = Fraction(-50)
YIELD_MAX_PCT = Fraction(500)

COUPON_TYPES = ("fixed", "zero", "step_up")
BUSINESS_DAY_RULES = ("SEBI", "NONE", "FOLLOWING", "PRECEDING")
COMPOUNDING_ALLOWED = (1, 2, 4, 12)


@dataclass(frozen=True)
class RateStep:
    start: date
    rate: Fraction  # decimal fraction, 0.0925 = 9.25 %


@dataclass(frozen=True)
class Amortization:
    on: date
    fraction: Fraction  # fraction of ORIGINAL face repaid on this coupon date


@dataclass(frozen=True)
class ExerciseOption:
    on: date
    price: Fraction  # fraction of outstanding principal, 1.02 = 102 %


@dataclass(frozen=True)
class TermSheet:
    name: str
    isin: str
    currency: str
    face: Fraction
    issue: date
    maturity: date
    coupon_type: str
    steps: tuple[RateStep, ...]
    frequency: int
    day_count: DayCount
    business_day: str
    calendar: HolidayCalendar
    first_coupon: date | None
    eom: bool
    amortization: tuple[Amortization, ...]
    redemption: Fraction
    calls: tuple[ExerciseOption, ...]
    puts: tuple[ExerciseOption, ...]
    ex_coupon_days: int

    @cached_property
    def digest(self) -> str:
        """SHA-256 of the canonical form (computed once per parsed term sheet)."""
        return sha256_hex(canonical_json(self.canonical()))

    def canonical(self) -> dict[str, Any]:
        """Normalised, order-independent representation used for hashing."""
        return {
            "name": self.name,
            "isin": self.isin,
            "currency": self.currency,
            "face": frac_str(self.face),
            "issue": self.issue.isoformat(),
            "maturity": self.maturity.isoformat(),
            "coupon_type": self.coupon_type,
            "steps": [[s.start.isoformat(), frac_str(s.rate)] for s in self.steps],
            "frequency": self.frequency,
            "day_count": self.day_count.value,
            "business_day": self.business_day,
            "calendar": [self.calendar.name, sorted(d.isoformat() for d in self.calendar.extra)],
            "first_coupon": self.first_coupon.isoformat() if self.first_coupon else None,
            "eom": self.eom,
            "amortization": [[a.on.isoformat(), frac_str(a.fraction)] for a in self.amortization],
            "redemption": frac_str(self.redemption),
            "calls": [[c.on.isoformat(), frac_str(c.price)] for c in self.calls],
            "puts": [[p.on.isoformat(), frac_str(p.price)] for p in self.puts],
            "ex_coupon_days": self.ex_coupon_days,
        }


def _pct(value: Any, field: str, lo: Fraction, hi: Fraction) -> Fraction:
    pct = to_frac(value, field)
    if not lo <= pct <= hi:
        raise ValidationError(f"{field}: must be between {lo} and {hi} percent", field=field, value=str(value))
    return pct / 100


def _require_dict(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{field}: expected an object", field=field)
    return value


def _require_list(value: Any, field: str, max_len: int) -> list[Any]:
    if not isinstance(value, list):
        raise ValidationError(f"{field}: expected a list", field=field)
    if len(value) > max_len:
        raise ValidationError(f"{field}: at most {max_len} entries allowed", field=field, count=len(value))
    return value


def _parse_options(raw: Any, field: str) -> tuple[ExerciseOption, ...]:
    out = []
    for k, item in enumerate(_require_list(raw or [], field, MAX_OPTIONS)):
        item = _require_dict(item, f"{field}[{k}]")
        price = to_frac(item.get("price_pct"), f"{field}[{k}].price_pct")
        if not 0 < price <= 1000:
            raise ValidationError(f"{field}[{k}].price_pct must be in (0, 1000]", field=field)
        out.append(ExerciseOption(to_date(item.get("date"), f"{field}[{k}].date"), price / 100))
    dates = [o.on for o in out]
    if len(set(dates)) != len(dates):
        raise ValidationError(f"{field}: duplicate dates", field=field)
    return tuple(sorted(out, key=lambda o: o.on))


def parse_terms(raw: Any) -> TermSheet:
    d = _require_dict(raw, "terms")

    face = to_frac(d.get("face_value", 100), "face_value")
    if not 0 < face <= MAX_FACE:
        raise ValidationError("face_value must be in (0, 1e12]", field="face_value", value=str(face))

    issue = to_date(d.get("issue_date"), "issue_date")
    maturity = to_date(d.get("maturity_date"), "maturity_date")
    if maturity <= issue:
        raise ValidationError("maturity_date must be after issue_date", field="maturity_date")
    if (maturity - issue).days > MAX_TENOR_YEARS * 366:
        raise ValidationError(f"tenor must not exceed {MAX_TENOR_YEARS} years", field="maturity_date")

    coupon = _require_dict(d.get("coupon", {"type": "zero"}), "coupon")
    ctype = str(coupon.get("type", "fixed")).lower()
    if ctype not in COUPON_TYPES:
        raise ValidationError("coupon.type must be fixed, zero or step_up", field="coupon.type", allowed=list(COUPON_TYPES))
    if ctype == "zero":
        steps: tuple[RateStep, ...] = (RateStep(issue, Fraction(0)),)
    elif ctype == "fixed":
        steps = (RateStep(issue, _pct(coupon.get("rate_pct"), "coupon.rate_pct", Fraction(0), Fraction(100))),)
    else:
        rows = _require_list(coupon.get("steps"), "coupon.steps", MAX_STEPS)
        parsed = []
        for k, row in enumerate(rows):
            row = _require_dict(row, f"coupon.steps[{k}]")
            parsed.append(
                RateStep(
                    to_date(row.get("from"), f"coupon.steps[{k}].from"),
                    _pct(row.get("rate_pct"), f"coupon.steps[{k}].rate_pct", Fraction(0), Fraction(100)),
                )
            )
        if not parsed:
            raise ValidationError("coupon.steps must not be empty", field="coupon.steps")
        parsed.sort(key=lambda s: s.start)
        if len({s.start for s in parsed}) != len(parsed):
            raise ValidationError("coupon.steps contain duplicate start dates", field="coupon.steps")
        if parsed[0].start > issue:
            raise ValidationError("first coupon step must start on or before issue_date", field="coupon.steps")
        steps = tuple(parsed)

    freq_raw = d.get("frequency", 1 if ctype == "zero" else 2)
    if isinstance(freq_raw, bool) or not isinstance(freq_raw, int) or freq_raw not in (1, 2, 4, 12):
        raise ValidationError("frequency must be 1, 2, 4 or 12", field="frequency", value=repr(freq_raw))

    try:
        dc = DayCount(str(d.get("day_count", "ACT_ACT_SEBI")).upper())
    except ValueError as exc:
        raise ValidationError(
            "unknown day_count", field="day_count", allowed=[x.value for x in DayCount]
        ) from exc

    bdc = str(d.get("business_day", "SEBI")).upper()
    if bdc not in BUSINESS_DAY_RULES:
        raise ValidationError("unknown business_day rule", field="business_day", allowed=list(BUSINESS_DAY_RULES))

    holidays_raw = _require_list(d.get("holidays", []), "holidays", 5000)
    holidays = [to_date(h, f"holidays[{k}]") for k, h in enumerate(holidays_raw)]
    cal = build_calendar(str(d.get("calendar", "WEEKENDS_ONLY")), holidays)

    first_coupon = to_date(d["first_coupon_date"], "first_coupon_date") if d.get("first_coupon_date") else None
    eom = d.get("eom", False)
    if not isinstance(eom, bool):  # bool("false") is True: accept only real JSON booleans
        raise ValidationError("eom must be true or false", field="eom", value=repr(eom)[:40])

    amort_rows = _require_list(d.get("amortization", []), "amortization", MAX_AMORT)
    amort_list = []
    for k, row in enumerate(amort_rows):
        row = _require_dict(row, f"amortization[{k}]")
        amort_list.append(
            Amortization(
                to_date(row.get("date"), f"amortization[{k}].date"),
                _pct(row.get("pct_of_face"), f"amortization[{k}].pct_of_face", Fraction(0), Fraction(100)),
            )
        )
    amort_list.sort(key=lambda a: a.on)
    if len({a.on for a in amort_list}) != len(amort_list):
        raise ValidationError("amortization has duplicate dates", field="amortization")
    if any(a.fraction == 0 for a in amort_list):
        raise ValidationError("amortization pct_of_face must be positive", field="amortization")
    if sum((a.fraction for a in amort_list), Fraction(0)) >= 1:
        raise ValidationError("amortization must leave a positive amount for the final redemption", field="amortization")

    redemption = to_frac(d.get("redemption_pct", 100), "redemption_pct")
    if not 0 < redemption <= 1000:
        raise ValidationError("redemption_pct must be in (0, 1000]", field="redemption_pct")

    ex_days = d.get("ex_coupon_days", 0)
    if isinstance(ex_days, bool) or not isinstance(ex_days, int) or not 0 <= ex_days <= 60:
        raise ValidationError("ex_coupon_days must be an integer in [0, 60]", field="ex_coupon_days")

    calls = _parse_options(d.get("calls"), "calls")
    puts = _parse_options(d.get("puts"), "puts")
    for kind, opts in (("calls", calls), ("puts", puts)):
        outside = [o.on.isoformat() for o in opts if not issue < o.on < maturity]
        if outside:
            raise ValidationError(f"{kind} dates must lie strictly between issue and maturity", field=kind, dates=outside)

    return TermSheet(
        name=str(d.get("name", ""))[:120],
        isin=str(d.get("isin", ""))[:20],
        currency=str(d.get("currency", "INR"))[:8],
        face=face,
        issue=issue,
        maturity=maturity,
        coupon_type=ctype,
        steps=steps,
        frequency=freq_raw,
        day_count=dc,
        business_day=bdc,
        calendar=cal,
        first_coupon=first_coupon,
        eom=eom,
        amortization=tuple(amort_list),
        redemption=redemption / 100,
        calls=calls,
        puts=puts,
        ex_coupon_days=ex_days,
    )


def parse_yield_pct(value: Any, field: str = "yield_pct") -> Fraction:
    """Annual yield in percent -> decimal fraction, bounded to [-50 %, 500 %]."""
    return _pct(value, field, YIELD_MIN_PCT, YIELD_MAX_PCT)


def parse_compounding(value: Any, frequency: int) -> int:
    if value is None or (isinstance(value, str) and value.lower() == "periodic"):
        return frequency
    if isinstance(value, bool) or not isinstance(value, int) or value not in COMPOUNDING_ALLOWED:
        raise ValidationError(
            "compounding must be 'periodic' or one of 1, 2, 4, 12", field="compounding", value=repr(value)
        )
    return value
