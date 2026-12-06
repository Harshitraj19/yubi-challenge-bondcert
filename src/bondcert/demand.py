"""Order-book demand curve and price elasticity of demand.

Demand at price P (per 100 face) is the quantity of bids whose limit price is at least P:

    Q(P) = sum_i q_i * 1[p_i >= P]          (non-increasing in P)

Elasticity is *estimated from the book*, never assumed:

* global (constant-elasticity) fit:  ln Q = a + eps * ln P        -> eps
* local elasticity at P0 from a quadratic fit in log-log space:   eps(P0) = b + 2 c ln P0
* 95 % intervals from a bootstrap over bids (multinomial resampling, fixed seed, so reproducible).

Link to rate risk. Since d ln P / d y = -D_mod, the yield semi-elasticity of demand is

    d ln Q / d y = eps * (-D_mod)        ->  a +1 bp yield move changes demand by -eps * D_mod * 0.01 %.

The book can be supplied by the caller or generated from a documented synthetic model
(log-normal limit prices around a reference price, log-normal order sizes).
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from .errors import ValidationError
from .util import to_float

MAX_BIDS = 20_000
BOOTSTRAP = 1000


def _replicates(n: int) -> int:
    """Bootstrap size, bounded so the (B x n) weight matrix stays small."""
    return int(min(BOOTSTRAP, max(100, 5_000_000 // n)))


def synthetic_book(seed: int, n: int, ref_price: float, dispersion: float = 0.012) -> tuple[np.ndarray, np.ndarray]:
    if not (10 <= n <= MAX_BIDS):
        raise ValidationError(f"synthetic n must be in [10, {MAX_BIDS}]", field="synthetic.n")
    if not (0 < ref_price < 1000 and 0 < dispersion < 0.5):
        raise ValidationError("synthetic ref_price/dispersion out of range", field="synthetic")
    rng = np.random.Generator(np.random.PCG64(seed))
    prices = ref_price * np.exp(rng.normal(0.0, dispersion, n))
    qty = np.exp(rng.normal(math.log(2_500_000), 0.8, n))
    return prices, qty


def parse_bids(raw: Any) -> tuple[np.ndarray, np.ndarray]:
    if not isinstance(raw, list) or not (10 <= len(raw) <= MAX_BIDS):
        raise ValidationError(f"bids must be a list of 10..{MAX_BIDS} entries", field="bids")
    p = np.empty(len(raw))
    q = np.empty(len(raw))
    for k, b in enumerate(raw):
        if not isinstance(b, dict):
            raise ValidationError("each bid must be an object with price and qty", field=f"bids[{k}]")
        # strict numeric parsing: rejects booleans, None, NaN/inf and absurd magnitudes with a typed error
        p[k] = to_float(b.get("price"), f"bids[{k}].price", 1e-9, 1e9)
        q[k] = to_float(b.get("qty"), f"bids[{k}].qty", 1e-9, 1e18)
    if not (np.all(p > 0) and np.all(q > 0)):
        raise ValidationError("bid prices and quantities must be positive", field="bids")
    return p, q


def _loglog_fits(grid: np.ndarray, q_mat: np.ndarray, p0: float) -> tuple[np.ndarray, np.ndarray]:
    """Global slope and local elasticity at p0 for each row of q_mat (rows = replicates)."""
    x = np.log(grid)
    y = np.log(np.maximum(q_mat, 1e-300))
    xc = x - x.mean()
    slope = (y - y.mean(axis=1, keepdims=True)) @ xc / float(xc @ xc)
    design = np.column_stack([np.ones_like(x), x, x**2])
    pinv = np.linalg.pinv(design)  # (3, G)
    coef = y @ pinv.T  # (R, 3)
    local = coef[:, 1] + 2.0 * coef[:, 2] * math.log(p0)
    return slope, local


def analyze(prices: np.ndarray, qty: np.ndarray, issue_size: float, ref_price: float | None = None,
            seed: int = 12345) -> dict[str, Any]:
    if issue_size <= 0 or not math.isfinite(issue_size):
        raise ValidationError("issue_size must be positive", field="issue_size")
    n = prices.size
    p0 = float(np.median(prices)) if ref_price is None else float(ref_price)
    lo_q, hi_q = np.quantile(prices, [0.10, 0.90])
    if not hi_q > lo_q * (1 + 1e-9):
        # a log-log slope needs price dispersion; a flat book would yield NaN, never a number
        raise ValidationError(
            "order book has no price dispersion between its 10th and 90th percentile: elasticity is undefined",
            field="bids",
        )
    grid = np.linspace(lo_q, hi_q, 25)
    mask = prices[:, None] >= grid[None, :]  # (n, G)
    weights = mask * qty[:, None]
    q_obs = weights.sum(axis=0)
    slope0, local0 = _loglog_fits(grid, q_obs[None, :], p0)

    rng = np.random.Generator(np.random.PCG64(seed))
    reps = _replicates(n)
    counts = rng.multinomial(n, np.full(n, 1.0 / n), size=reps).astype(np.float64)
    q_boot = counts @ weights  # (B, G)
    slope_b, local_b = _loglog_fits(grid, q_boot, p0)

    curve_grid = np.linspace(prices.min(), prices.max(), 80)
    q_curve = ((prices[:, None] >= curve_grid[None, :]) * qty[:, None]).sum(axis=0)

    order = np.argsort(-prices, kind="stable")
    cum = np.cumsum(qty[order])
    total = float(cum[-1])
    if total >= issue_size:
        k = int(np.searchsorted(cum, issue_size, side="left"))
        cutoff = float(prices[order][k])
        status = "COVERED"
    else:
        cutoff = float(prices.min())
        status = "UNDERSUBSCRIBED"
    q_at_p0 = float(((prices >= p0) * qty).sum())
    return {
        "n_bids": n,
        "total_quantity": total,
        "reference_price": p0,
        "elasticity_global": float(slope0[0]),
        "elasticity_global_ci95": [float(np.percentile(slope_b, 2.5)), float(np.percentile(slope_b, 97.5))],
        "elasticity_at_reference": float(local0[0]),
        "elasticity_at_reference_ci95": [float(np.percentile(local_b, 2.5)), float(np.percentile(local_b, 97.5))],
        "bootstrap_replicates": reps,
        "bootstrap_seed": seed,
        "demand_curve": {"price": curve_grid.tolist(), "quantity": q_curve.tolist()},
        "fit_grid": {"price": grid.tolist(), "quantity": q_obs.tolist()},
        "issue_size": issue_size,
        "coverage_at_reference": q_at_p0 / issue_size,
        "cutoff_price": cutoff,
        "book_status": status,
    }


def link_to_duration(result: dict[str, Any], modified_duration: float) -> dict[str, float]:
    eps = result["elasticity_at_reference"]
    return {
        "modified_duration": modified_duration,
        "yield_semi_elasticity_per_unit": eps * (-modified_duration),
        "demand_change_pct_per_bp_yield_rise": -eps * modified_duration * 0.01,
    }
