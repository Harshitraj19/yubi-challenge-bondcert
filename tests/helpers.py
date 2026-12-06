"""Shared test helpers: request builders and an independent Excel-PRICE reference implementation."""

from __future__ import annotations

from datetime import date
from typing import Any

from bondcert.daycount import _thirty_360_days, add_months


def terms(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "face_value": "100",
        "issue_date": "2024-01-15",
        "maturity_date": "2034-01-15",
        "coupon": {"type": "fixed", "rate_pct": "8"},
        "frequency": 2,
        "day_count": "THIRTY_360_US",
        "business_day": "NONE",
        "calendar": "WEEKENDS_ONLY",
    }
    base.update(overrides)
    return base


def request(settlement: str = "2026-03-20", yield_pct: str = "9", **term_overrides: Any) -> dict[str, Any]:
    return {"terms": terms(**term_overrides), "settlement": settlement, "yield_pct": yield_pct}


def excel_price(settle: date, maturity: date, rate: float, yld: float, redemption: float, freq: int,
                basis: str) -> tuple[float, float]:
    """Excel PRICE() formula for a regular bond with more than one coupon remaining.

    basis: "30/360" (Excel basis 0) or "ACT/ACT" (Excel basis 1). Returns (clean, dirty) per 100.
    """
    step = 12 // freq
    dates = [maturity]
    k = 1
    while True:
        d = add_months(maturity, -step * k, maturity.day, False)
        if d <= settle:
            pcd = d
            ncd = dates[-1]
            break
        dates.append(d)
        k += 1
    n = len(dates)
    assert n > 1, "Excel uses a different (simple-interest) formula for the last coupon period"
    if basis == "30/360":
        e = 360 // freq
        a = _thirty_360_days(pcd, settle, True)
        dsc = e - a
    else:
        e = (ncd - pcd).days
        a = (settle - pcd).days
        dsc = (ncd - settle).days
    c = 100 * rate / freq
    p = sum(c / (1 + yld / freq) ** (j - 1 + dsc / e) for j in range(1, n + 1))
    p += redemption / (1 + yld / freq) ** (n - 1 + dsc / e)
    return p - c * a / e, p
