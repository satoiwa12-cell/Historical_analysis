"""Pure technical & historical indicator functions (no I/O or network)."""

from __future__ import annotations

import numpy as np
import pandas as pd


def calc_ma(series: pd.Series, window: int) -> pd.Series:
    """Calculate simple moving average with strict minimum window."""
    if window <= 0:
        raise ValueError("window must be positive")
    s = pd.to_numeric(series, errors="coerce")
    return s.rolling(window=window, min_periods=window).mean()


def calc_percentile_rank(series: pd.Series, window: int) -> float:
    """Return latest value percentile rank (0.0-100.0) within trailing window."""
    if window <= 1:
        raise ValueError("window must be greater than 1")
    s = pd.to_numeric(series, errors="coerce").dropna()
    if len(s) < window:
        raise ValueError(f"insufficient observations: {len(s)} < {window}")
    tail = s.iloc[-window:]
    latest = float(tail.iloc[-1])
    low = float(tail.min())
    high = float(tail.max())
    if np.isclose(high, low):
        return 50.0
    pct = (latest - low) / (high - low) * 100.0
    return float(np.clip(pct, 0.0, 100.0))


def calc_rrg(target: pd.Series, benchmark: pd.Series, window: int = 60) -> dict[str, object]:
    """Calculate RRG RS-Ratio, RS-Momentum (base 100), and quadrant."""
    aligned = pd.DataFrame(
        {
            "target": pd.to_numeric(target, errors="coerce"),
            "bench": pd.to_numeric(benchmark, errors="coerce"),
        }
    ).dropna()
    aligned = aligned[aligned["bench"] > 0]
    min_req = window * 2
    if len(aligned) < min_req:
        raise ValueError(f"insufficient aligned observations for RRG: {len(aligned)} < {min_req}")

    rs = aligned["target"] / aligned["bench"]
    rs_mean = rs.rolling(window=window, min_periods=window).mean()
    rs_std = rs.rolling(window=window, min_periods=window).std(ddof=0).replace(0.0, np.nan)
    rs_ratio = 100.0 + ((rs - rs_mean) / rs_std) * 10.0

    mom_mean = rs_ratio.rolling(window=max(10, window // 3), min_periods=max(10, window // 3)).mean()
    mom_std = rs_ratio.rolling(window=max(10, window // 3), min_periods=max(10, window // 3)).std(ddof=0).replace(0.0, np.nan)
    rs_momentum = 100.0 + ((rs_ratio - mom_mean) / mom_std) * 10.0

    ratio_val = float(rs_ratio.dropna().iloc[-1])
    mom_val = float(rs_momentum.dropna().iloc[-1])

    if ratio_val < 100.0 and mom_val >= 100.0:
        quadrant = "Improving"
    elif ratio_val >= 100.0 and mom_val >= 100.0:
        quadrant = "Leading"
    elif ratio_val < 100.0 and mom_val < 100.0:
        quadrant = "Lagging"
    else:
        quadrant = "Weakening"

    return {
        "rs_ratio": round(ratio_val, 2),
        "rs_momentum": round(mom_val, 2),
        "quadrant": quadrant,
    }


def calc_lower_wick_ratio(open_: float, high: float, low: float, close: float) -> float:
    """Calculate lower shadow ratio relative to full candle range (0.0-1.0)."""
    full_range = high - low
    if full_range <= 0.0:
        return 0.0
    body_bottom = min(open_, close)
    lower_wick = max(0.0, body_bottom - low)
    return float(np.clip(lower_wick / full_range, 0.0, 1.0))

