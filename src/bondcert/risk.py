"""Interest-rate risk metrics (analytic, float64).

With t_k = e_k / f (years from settlement) and P = sum_k cf_k (1 + y/m) ** (-m t_k):

    Macaulay duration  D   = sum t_k PV_k / P
    Modified duration  D*  = D / (1 + y/m)                  = -(1/P) dP/dy
    Convexity          C   = sum t_k (t_k + 1/m) PV_k / (P (1 + y/m)^2)   = (1/P) d2P/dy2
    DV01               = D* * P * 1e-4                      (price drop for +1 bp)

These are *not* interval-certified (they are sensitivities, not quoted prices); ``tests`` validate
them against central finite differences of the certified price and a 60-digit analytic oracle.
"""

from __future__ import annotations

import math
from fractions import Fraction

import numpy as np

from .kernel import log_discount_per_period
from .schedule import SettleContext


def risk_metrics(ctx: SettleContext, y: Fraction, m: int) -> dict[str, float]:
    f = ctx.frequency
    big_l = log_discount_per_period(y, m, f)
    pv = ctx.cf_float * np.exp(-ctx.e_float * big_l)
    p = float(pv.sum())
    t = ctx.e_float / f
    d_mac = float((t * pv).sum() / p)
    one_plus = 1.0 + float(y) / m
    d_mod = d_mac / one_plus
    convexity = float((t * (t + 1.0 / m) * pv).sum() / (p * one_plus**2))
    dv01 = d_mod * p * 1e-4
    face = float(ctx.face)
    return {
        "macaulay_duration_years": d_mac,
        "modified_duration": d_mod,
        "convexity": convexity,
        "dv01_amount": dv01,
        "dv01_per100": dv01 * 100.0 / face,
        "dirty_float": p,
        "yield_elasticity_of_price": -d_mod * float(y) if math.isfinite(d_mod) else float("nan"),
    }
