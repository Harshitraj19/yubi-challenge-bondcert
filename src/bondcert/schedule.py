"""Cash-flow schedule generation and settlement context.

``build_schedule`` turns a ``TermSheet`` into exact cash flows (``Fraction`` amounts):

* regular, short-first or long-first coupon periods on a maturity-anchored grid,
* fixed, zero and step-up coupons (the rate in force at the START of a period applies),
* amortising principal on coupon dates, redemption premium/discount,
* SEBI holiday handling: a coupon falling on a non-business day is PAID on the next business
  day but its amount and all later dates are unchanged; redemption (and interest at maturity)
  falling on a non-business day is paid on the previous business day.

``Schedule.context`` then fixes a settlement date: which flows are still live, the exact accrued
interest, the exact fractional position of the settlement date inside its coupon period, and the
discount exponent of every live flow.
"""

from __future__ import annotations

import threading
from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction

import numpy as np

from .daycount import Grid, year_fraction
from .errors import ScheduleError, ValidationError
from .terms import TermSheet

MAX_PERIODS = 1300
_CTX_CACHE_MAX = 8  # settlement dates memoised per instrument (T+0..T+n around "today")


@dataclass(frozen=True)
class Flow:
    kind: str  # "coupon" | "principal"
    sched: date  # scheduled (unadjusted) date: drives accrual and discount timing
    pay: date  # date the cash actually moves
    amount: Fraction
    pos: int  # grid index of the scheduled date (<= 0)


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    end_idx: int
    outstanding: Fraction  # fraction of face outstanding during the period
    out_after: Fraction  # fraction outstanding after any amortisation at `end`
    rate: Fraction


@dataclass(frozen=True)
class SettleContext:
    settle: date
    live: tuple[Flow, ...]
    live_e: tuple[Fraction, ...]  # exact discount exponent (in grid periods) per live flow
    cf_exact: tuple[Fraction, ...]  # amounts aggregated by scheduled position
    e_exact: tuple[Fraction, ...]
    cf_float: np.ndarray
    e_float: np.ndarray
    frac: Fraction
    accrued: Fraction
    prev_sched: date
    next_sched: date | None
    in_ex: bool
    warnings: tuple[str, ...]
    frequency: int
    face: Fraction


class Schedule:
    def __init__(self, terms: TermSheet, grid: Grid, periods: tuple[Period, ...], flows: tuple[Flow, ...]) -> None:
        self.terms = terms
        self.grid = grid
        self.periods = periods
        self.flows = flows
        self.coupon_dates = tuple(p.end for p in periods)
        self._by_start = {p.start: p for p in periods}
        self._by_end = {p.end: p for p in periods}
        # settlement contexts are immutable, so they are memoised per settlement date: re-pricing
        # the same instrument at many yields (a ladder, an intraday refresh) skips all Fraction work
        self._ctx_cache: OrderedDict[date, SettleContext] = OrderedDict()
        self._ctx_lock = threading.Lock()

    # ------------------------------------------------------------------ exercise variants
    def variant_flows(self, exercise: date, price: Fraction) -> tuple[Flow, ...]:
        """Flows if the bond is redeemed early on coupon date ``exercise`` at ``price`` x outstanding."""
        t = self.terms
        if exercise not in self._by_end or exercise == t.maturity:
            raise ScheduleError(
                "call/put dates must be coupon dates before maturity", date=exercise.isoformat()
            )
        period = self._by_end[exercise]
        kept = [f for f in self.flows if f.sched < exercise]
        for f in self.flows:
            if f.sched == exercise and f.kind == "coupon":
                # interest due on the exercise date is paid together with the redemption (SEBI:
                # previous business day), exactly like interest at maturity
                kept.append(Flow("coupon", f.sched, _pay_date(t, exercise, "coupon", True), f.amount, f.pos))
        # amortisation instalment on the exercise date itself (kind principal, sched == exercise)
        kept += [f for f in self.flows if f.sched == exercise and f.kind == "principal"]
        redemption = t.face * period.out_after * price
        kept.append(
            Flow("principal", exercise, _pay_date(t, exercise, "principal", True), redemption, period.end_idx)
        )
        return tuple(kept)

    # ------------------------------------------------------------------ settlement
    def context(self, settle: date, flows: tuple[Flow, ...] | None = None) -> SettleContext:
        """Settlement context for the bond's own flows (memoised) or for an exercise variant."""
        if flows is not None:
            return self._build_context(settle, flows)
        with self._ctx_lock:
            hit = self._ctx_cache.get(settle)
            if hit is not None:
                self._ctx_cache.move_to_end(settle)
                return hit
        built = self._build_context(settle, self.flows)
        with self._ctx_lock:
            self._ctx_cache[settle] = built
            while len(self._ctx_cache) > _CTX_CACHE_MAX:
                self._ctx_cache.popitem(last=False)
        return built

    def _build_context(self, settle: date, source: tuple[Flow, ...]) -> SettleContext:
        t = self.terms
        if settle < t.issue:
            raise ValidationError("settlement is before issue_date", field="settlement", value=settle.isoformat())
        live = [f for f in source if f.pay > settle]
        in_ex = False
        if t.ex_coupon_days > 0:
            kept = []
            for f in live:
                if f.kind == "coupon" and f.sched > settle and f.sched - timedelta(days=t.ex_coupon_days) <= settle:
                    in_ex = True
                    continue
                kept.append(f)
            live = kept
        if not live:
            raise ScheduleError("no cash flows remain after the settlement date", settle=settle.isoformat())

        warnings: list[str] = []
        k = bisect_right(self.coupon_dates, settle)
        prev = self.coupon_dates[k - 1] if k > 0 else t.issue
        nxt = self.coupon_dates[k] if k < len(self.coupon_dates) else None

        grid = self.grid
        dc = t.day_count
        if nxt is None:
            accrued = Fraction(0)
            warnings.append("settlement is on/after the final scheduled date: payment still pending, accrued set to 0")
        else:
            period = self._by_start[prev]
            base = t.face * period.outstanding * period.rate
            if in_ex:
                accrued = -base * year_fraction(dc, settle, period.end, grid)
            else:
                accrued = base * year_fraction(dc, prev, settle, grid)

        i = grid.locate(settle)
        per = year_fraction(dc, grid.date(i), grid.date(i + 1), grid)
        frac = year_fraction(dc, grid.date(i), settle, grid) / per

        agg: dict[int, Fraction] = {}
        expo: dict[int, Fraction] = {}  # one exact exponent per grid position, shared by its flows
        live_e: list[Fraction] = []
        zero = Fraction(0)
        for f in live:
            e = expo.get(f.pos)
            if e is None:
                e = expo[f.pos] = max(f.pos - i - frac, zero)
            live_e.append(e)
            agg[f.pos] = agg.get(f.pos, zero) + f.amount
            if f.sched <= settle:
                warnings.append(
                    f"settlement falls between the scheduled date ({f.sched.isoformat()}) and the shifted "
                    f"payment date ({f.pay.isoformat()}); that flow is still receivable and is discounted at exponent 0"
                )
        poses = sorted(agg)
        cf_exact = tuple(agg[p] for p in poses)
        e_exact = tuple(expo[p] for p in poses)
        cf_float = np.array([float(c) for c in cf_exact], dtype=np.float64)
        e_float = np.array([float(e) for e in e_exact], dtype=np.float64)
        cf_float.setflags(write=False)  # shared through the cache: must never be mutated
        e_float.setflags(write=False)
        return SettleContext(
            settle=settle,
            live=tuple(live),
            live_e=tuple(live_e),
            cf_exact=cf_exact,
            e_exact=e_exact,
            cf_float=cf_float,
            e_float=e_float,
            frac=frac,
            accrued=accrued,
            prev_sched=prev,
            next_sched=nxt,
            in_ex=in_ex,
            warnings=tuple(dict.fromkeys(warnings)),
            frequency=t.frequency,
            face=t.face,
        )


def _pay_date(t: TermSheet, sched: date, kind: str, final: bool) -> date:
    rule = t.business_day
    cal = t.calendar
    if rule == "NONE":
        return sched
    if rule == "FOLLOWING":
        return cal.following(sched)
    if rule == "PRECEDING":
        return cal.preceding(sched)
    # SEBI: redemption (and interest paid with it at maturity) -> previous business day,
    # all other coupons -> next business day
    if kind == "principal" or final:
        return cal.preceding(sched)
    return cal.following(sched)


def _rate_at(t: TermSheet, d: date) -> Fraction:
    rate = t.steps[0].rate
    for s in t.steps:
        if s.start <= d:
            rate = s.rate
        else:
            break
    return rate


def build_schedule(t: TermSheet) -> Schedule:
    grid = Grid(t.maturity, t.frequency, t.eom)
    i_first = grid.locate(t.issue) + 1
    if t.first_coupon is not None and t.coupon_type != "zero":
        j = grid.locate(t.first_coupon)
        if grid.date(j) != t.first_coupon:
            raise ScheduleError(
                "first_coupon_date is not on the regular coupon grid anchored at maturity",
                first_coupon_date=t.first_coupon.isoformat(),
            )
        if t.first_coupon <= t.issue:
            raise ScheduleError("first_coupon_date must be after issue_date")
        i_first = j
    if t.coupon_type == "zero":
        i_first = 0
    idxs = list(range(i_first, 1))
    if not idxs or len(idxs) > MAX_PERIODS:
        raise ScheduleError("unsupported number of coupon periods", periods=len(idxs))

    ends = [grid.date(i) for i in idxs]
    starts = [t.issue, *ends[:-1]]
    coupon_ends = set(ends[:-1])
    for kind, opts in (("calls", t.calls), ("puts", t.puts)):
        stray_opts = [o.on.isoformat() for o in opts if o.on not in coupon_ends]
        if stray_opts:
            raise ScheduleError(f"{kind} dates must be coupon dates before maturity", field=kind, dates=stray_opts)
    amort = {a.on: a.fraction for a in t.amortization}
    stray = [d for d in amort if d not in ends[:-1]]
    if stray:
        raise ScheduleError(
            "amortisation dates must be coupon dates before maturity", dates=[d.isoformat() for d in stray]
        )

    periods: list[Period] = []
    flows: list[Flow] = []
    out = Fraction(1)
    last = len(idxs) - 1
    base_key: tuple[Fraction, Fraction] | None = None
    base = Fraction(0)
    for k, (s, e, idx) in enumerate(zip(starts, ends, idxs, strict=True)):
        rate = _rate_at(t, s)
        out_after = out - amort.get(e, Fraction(0)) if k != last else Fraction(0)
        periods.append(Period(s, e, idx, out, out_after, rate))
        if t.coupon_type != "zero" and rate != 0:
            if base_key != (out, rate):  # face * outstanding * rate changes only at a step or amortisation
                base_key, base = (out, rate), t.face * out * rate
            interest = base * year_fraction(t.day_count, s, e, grid)
            if interest != 0:
                flows.append(Flow("coupon", e, _pay_date(t, e, "coupon", k == last), interest, idx))
        if k != last and e in amort:
            flows.append(Flow("principal", e, _pay_date(t, e, "principal", False), t.face * amort[e], idx))
        if k == last:
            flows.append(
                Flow("principal", e, _pay_date(t, e, "principal", True), t.face * out * t.redemption, idx)
            )
        out = out_after
    return Schedule(t, grid, tuple(periods), tuple(flows))


# ---------------------------------------------------------------------- schedule cache
class _WeightedLRU(OrderedDict[str, Schedule]):
    """LRU bounded by total cash-flow count, not entry count: a 100-year monthly bond weighs ~20x a
    5-year semi-annual one, so memory stays bounded whatever the instrument mix (measured ~0.33 KB
    per flow including one settlement context, i.e. roughly 130 MB at the default budget).
    ``clear()`` also resets the weight."""

    def __init__(self, budget: int) -> None:
        super().__init__()
        self.budget = budget
        self.weight = 0

    @staticmethod
    def weigh(s: Schedule) -> int:
        return len(s.flows) + len(s.periods) + 8

    def put(self, key: str, value: Schedule) -> None:
        if key in self:
            self.weight -= self.weigh(self[key])
        self[key] = value
        self.move_to_end(key)
        self.weight += self.weigh(value)
        while self.weight > self.budget and len(self) > 1:
            _, old = self.popitem(last=False)
            self.weight -= self.weigh(old)

    def clear(self) -> None:
        super().clear()
        self.weight = 0


_CACHE_FLOW_BUDGET = 400_000
_CACHE = _WeightedLRU(_CACHE_FLOW_BUDGET)
_CACHE_LOCK = threading.Lock()


def terms_hash(t: TermSheet) -> str:
    return t.digest


def get_schedule(t: TermSheet) -> Schedule:
    """Memoised ``build_schedule``; schedules are immutable so sharing across threads is safe."""
    key = terms_hash(t)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
            return hit
    built = build_schedule(t)
    with _CACHE_LOCK:
        _CACHE.put(key, built)
    return built
