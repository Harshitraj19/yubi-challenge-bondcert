"""Independent cross-check against QuantLib (an unrelated, widely used implementation).

Scope: plain fixed-rate bonds on a regular coupon grid, where QuantLib's conventions and ours are
the same by definition (ICMA actual/actual and 30/360 US). SEBI's holiday/leap-year rules are not
QuantLib features, so they are covered by exact hand-computed tests instead.

Documented divergence (docs/DECISIONS.md, ADR-6). QuantLib discounts every coupon by that coupon's
OWN accrual year fraction, so under 30/360 US a February-end period (28/360) is discounted by 28/30
of a period. BondCert, like Excel PRICE and the ISMA/street yield formula, places successive
coupons exactly one period apart. The two agree whenever no 30/360 end-of-month quirk occurs, i.e.
for anchor days 1..27, which is what this test samples.
"""

import random
from datetime import date

import pytest

ql = pytest.importorskip("QuantLib")

from bondcert import service  # noqa: E402
from bondcert.daycount import add_months  # noqa: E402


def qld(d: date):
    return ql.Date(d.day, d.month, d.year)


def reference(issue, maturity, rate, yld, freq, dc_name, settle):
    ql.Settings.instance().evaluationDate = qld(settle)
    freq_ql = {1: ql.Annual, 2: ql.Semiannual, 4: ql.Quarterly, 12: ql.Monthly}[freq]
    sched = ql.Schedule(qld(issue), qld(maturity), ql.Period(freq_ql), ql.NullCalendar(), ql.Unadjusted,
                        ql.Unadjusted, ql.DateGeneration.Backward, False)
    dc = ql.ActualActual(ql.ActualActual.ISMA, sched) if dc_name == "ACT_ACT_ICMA" else ql.Thirty360(ql.Thirty360.USA)
    bond = ql.FixedRateBond(0, 100.0, sched, [rate], dc)
    d = qld(settle)
    return (bond.cleanPrice(yld, dc, ql.Compounded, freq_ql, d), bond.dirtyPrice(yld, dc, ql.Compounded, freq_ql, d),
            bond.accruedAmount(d))


@pytest.mark.parametrize("dc", ["ACT_ACT_ICMA", "THIRTY_360_US"])
def test_matches_quantlib_on_random_regular_bonds(dc):
    rng = random.Random(2024)
    checked = 0
    worst = 0.0
    for _ in range(250):
        freq = rng.choice([1, 2, 4, 12])
        years = rng.randint(2, 20)
        day = rng.randint(1, 27)
        maturity = date(rng.randint(2030, 2045), rng.randint(1, 12), day)
        issue = add_months(maturity, -12 * years, day, False)
        span = (maturity - issue).days
        settle = date.fromordinal(issue.toordinal() + rng.randint(1, span - 60))
        if settle.weekday() >= 5:
            continue
        rate = round(rng.uniform(1, 15), 2)
        yld = round(rng.uniform(0.5, 18), 3)
        ours = service.price({
            "terms": {"face_value": "100", "issue_date": issue.isoformat(), "maturity_date": maturity.isoformat(),
                      "coupon": {"type": "fixed", "rate_pct": str(rate)}, "frequency": freq, "day_count": dc,
                      "business_day": "NONE", "calendar": "WEEKENDS_ONLY"},
            "settlement": settle.isoformat(), "yield_pct": str(yld), "dp_per100": 10})
        clean, dirty, acc = reference(issue, maturity, rate / 100, yld / 100, freq, dc, settle)
        diffs = (abs(float(ours["prices"]["clean_per100"]) - clean), abs(float(ours["prices"]["dirty_per100"]) - dirty),
                 abs(float(ours["prices"]["accrued_per100"]) - acc))
        worst = max(worst, *diffs)
        assert max(diffs) < 5e-8, (issue, maturity, rate, yld, freq, settle, diffs)
        checked += 1
    assert checked > 100
    print(f"\n{dc}: {checked} bonds, worst |ours - QuantLib| = {worst:.2e} per 100")
