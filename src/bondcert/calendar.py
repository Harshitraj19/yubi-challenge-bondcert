"""Business-day calendars.

Two presets ship with the engine, and callers can add any explicit holiday dates:

* ``WEEKENDS_ONLY``   - Saturday/Sunday only.
* ``IN_SAMPLE_FIXED`` - weekends plus four *fixed-date* Indian national holidays
  (26 Jan, 15 Aug, 2 Oct, 25 Dec). Movable festival holidays (Holi, Diwali, ...) change every
  year and must be supplied through ``holidays`` - this preset is a labelled SAMPLE, not an
  official Mumbai money-market calendar.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .errors import ValidationError

_MAX_ROLL = 31

PRESETS: dict[str, frozenset[tuple[int, int]]] = {
    "WEEKENDS_ONLY": frozenset(),
    "IN_SAMPLE_FIXED": frozenset({(1, 26), (8, 15), (10, 2), (12, 25)}),
}


@dataclass(frozen=True)
class HolidayCalendar:
    name: str
    fixed: frozenset[tuple[int, int]]
    extra: frozenset[date]

    def is_business_day(self, d: date) -> bool:
        if d.weekday() >= 5:
            return False
        if (d.month, d.day) in self.fixed:
            return False
        return d not in self.extra

    def following(self, d: date) -> date:
        cur = d
        for _ in range(_MAX_ROLL):
            if self.is_business_day(cur):
                return cur
            cur += timedelta(days=1)
        raise ValidationError("calendar has no business day within 31 days", date=d.isoformat())

    def preceding(self, d: date) -> date:
        cur = d
        for _ in range(_MAX_ROLL):
            if self.is_business_day(cur):
                return cur
            cur -= timedelta(days=1)
        raise ValidationError("calendar has no business day within 31 days", date=d.isoformat())


def build_calendar(name: str, holidays: list[date] | None = None) -> HolidayCalendar:
    key = name.strip().upper()
    if key not in PRESETS:
        raise ValidationError(
            f"unknown calendar {name!r}", field="calendar", allowed=sorted(PRESETS)
        )
    return HolidayCalendar(key, PRESETS[key], frozenset(holidays or ()))
