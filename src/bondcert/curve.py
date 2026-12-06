"""Zero-curve bootstrap and Z-spread.

Par yields (semi-annual, nominal) are linearly interpolated to a 6-month grid and bootstrapped
into discount factors:  DF_j = (1 - c_j/2 * sum_{i<j} DF_i) / (1 + c_j/2).
Between grid nodes discount factors are interpolated log-linearly (piecewise-constant forwards).
Extrapolation is refused. A bond is priced as sum CF * DF(t) * exp(-z t) with t = ACT/365F years
from settlement to the payment date; the Z-spread z is the constant continuously-compounded
spread that reprices the bond to a given dirty price.

The bundled curve ``sample_gsec_par_curve.json`` is ILLUSTRATIVE, not market data.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from importlib import resources
from typing import Any

import numpy as np

from .errors import SolverError, ValidationError
from .schedule import SettleContext
from .util import to_float


@dataclass(frozen=True)
class ZeroCurve:
    times: np.ndarray  # grid nodes in years, starting at 0
    dfs: np.ndarray  # discount factors, dfs[0] = 1
    label: str

    def df(self, t: np.ndarray) -> np.ndarray:
        if np.any(t > self.times[-1] + 1e-12):
            raise ValidationError(
                "cash flow beyond the end of the curve (extrapolation is refused)",
                curve_end_years=float(self.times[-1]),
            )
        logs = np.log(self.dfs)
        return np.asarray(np.exp(np.interp(np.maximum(t, 0.0), self.times, logs)))

    def zero_rates_pct(self) -> list[float]:
        t, d = self.times[1:], self.dfs[1:]
        return [float(v) for v in (-np.log(d) / t * 100.0)]


def bootstrap_par_curve(tenors: list[float], par_pct: list[float], label: str = "custom") -> ZeroCurve:
    if len(tenors) != len(par_pct) or len(tenors) < 2:
        raise ValidationError("curve needs at least two (tenor, par yield) points of equal length")
    if any(b <= a for a, b in zip(tenors, tenors[1:], strict=False)):
        raise ValidationError("curve tenors must be strictly increasing")
    if tenors[0] > 0.5 + 1e-12:
        raise ValidationError("curve must start at a tenor of 0.5 years or less")
    if not all(math.isfinite(x) and -5 < x < 100 for x in par_pct):
        raise ValidationError("par yields must be finite percentages in (-5, 100)")
    n = int(math.floor(tenors[-1] / 0.5 + 1e-9))
    grid = 0.5 * np.arange(1, n + 1)
    par = np.interp(grid, tenors, par_pct) / 100.0
    dfs = np.empty(n + 1)
    dfs[0] = 1.0
    annuity = 0.0
    for j in range(1, n + 1):
        c = par[j - 1] / 2.0
        dfs[j] = (1.0 - c * annuity) / (1.0 + c)
        if dfs[j] <= 0:
            raise ValidationError("par curve implies a non-positive discount factor", node_years=float(grid[j - 1]))
        annuity += dfs[j]
    return ZeroCurve(np.concatenate([[0.0], grid]), dfs, label)


@lru_cache(maxsize=1)
def sample_curve() -> ZeroCurve:
    raw = json.loads(resources.files("bondcert").joinpath("data/sample_gsec_par_curve.json").read_text())
    return bootstrap_par_curve(raw["tenors_years"], raw["par_yields_pct"], raw["label"])


def curve_from_request(spec: Any) -> ZeroCurve:
    if spec in (None, "sample"):
        return sample_curve()
    if isinstance(spec, dict):
        tenors, pars = spec.get("tenors_years", []), spec.get("par_yields_pct", [])
        if not isinstance(tenors, list) or not isinstance(pars, list) or len(tenors) > 200 or len(pars) > 200:
            raise ValidationError("tenors_years and par_yields_pct must be lists of at most 200 numbers")
        return bootstrap_par_curve(
            [to_float(x, f"curve.tenors_years[{k}]", 0.0, 200.0) for k, x in enumerate(tenors)],
            [to_float(x, f"curve.par_yields_pct[{k}]", -100.0, 1000.0) for k, x in enumerate(pars)],
            str(spec.get("label", "custom"))[:80],
        )
    raise ValidationError("curve must be 'sample' or an object with tenors_years and par_yields_pct")


def _times(ctx: SettleContext) -> tuple[np.ndarray, np.ndarray]:
    t = np.array([(f.pay - ctx.settle).days / 365.0 for f in ctx.live])
    amt = np.array([float(f.amount) for f in ctx.live])
    return t, amt


def dirty_from_curve(ctx: SettleContext, curve: ZeroCurve, z: float = 0.0) -> float:
    t, amt = _times(ctx)
    return float(np.sum(amt * curve.df(t) * np.exp(-z * t)))


def solve_zspread(ctx: SettleContext, curve: ZeroCurve, target_dirty: float) -> float:
    """Z-spread (decimal, continuous) so that curve pricing equals ``target_dirty``."""
    lo, hi = -0.10, 2.0
    f_lo = dirty_from_curve(ctx, curve, lo) - target_dirty
    f_hi = dirty_from_curve(ctx, curve, hi) - target_dirty
    if f_lo < 0 or f_hi > 0:
        raise SolverError("price is not attainable for Z-spreads in [-1000 bp, 20000 bp]", target=target_dirty)
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if dirty_from_curve(ctx, curve, mid) > target_dirty:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-15:
            break
    return 0.5 * (lo + hi)


def settle_label(d: date) -> str:
    return d.isoformat()
