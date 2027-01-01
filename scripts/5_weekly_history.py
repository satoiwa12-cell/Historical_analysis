"""Build weekly long-horizon (15-20y) regime and forward return history_stats.json."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.utils.io_schema import (  # noqa: E402
    ContractError,
    EXIT_CONFIG,
    EXIT_OK,
    atomic_write_json,
    load_and_validate_config,
    validate_history_stats_json,
)

JST = timezone(timedelta(hours=9))


def _to_series(rows: list[dict[str, Any]], key: str = "value") -> pd.Series:
    if not rows:
        return pd.Series(dtype=float)
    df = pd.DataFrame(rows)
    if "date" not in df.columns or key not in df.columns:
        return pd.Series(dtype=float)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df[key] = pd.to_numeric(df[key], errors="coerce")
    df = df.dropna(subset=["date", key]).sort_values("date").drop_duplicates(subset=["date"], keep="last")
    if df.empty:
        return pd.Series(dtype=float)
    return pd.Series(df[key].to_numpy(dtype=float), index=df["date"])


def _percentile_15y(s: pd.Series) -> float:
    s = s.dropna()
    if len(s) < 2:
        return 50.0
    rank = float((s <= s.iloc[-1]).sum()) / float(len(s)) * 100.0
    return round(float(np.clip(rank, 0.0, 100.0)), 1)


def _forward_stats(closes: pd.Series, horizon: int) -> dict[str, Any]:
    s = closes.dropna()
    if len(s) <= horizon + 5:
        return {"n": 0, "median_ret_pct": 0.0, "win_rate": 0.0, "max_dd_pct": 0.0}
    rets = (s.shift(-horizon) / s - 1.0).dropna() * 100.0
    if rets.empty:
        return {"n": 0, "median_ret_pct": 0.0, "win_rate": 0.0, "max_dd_pct": 0.0}
    return {
        "n": int(len(rets)),
        "median_ret_pct": round(float(rets.median()), 2),
        "win_rate": round(float((rets > 0).mean()), 2),
        "max_dd_pct": round(float(rets.min()), 2),
    }


def _resolve_sector_series(
    sec: dict[str, Any],
    yf_prices_map: dict[str, list[dict[str, Any]]],
    jq_prices_map: dict[str, list[dict[str, Any]]],
) -> list[pd.Series]:
    series_list: list[pd.Series] = []
    yf_proxies = sec.get("yf_proxies", [])
    jq_proxies = sec.get("proxies", [])

    for idx_p, tk in enumerate(yf_proxies):
        rows = yf_prices_map.get(tk, [])
        s = _to_series(rows, "close")
        if not s.empty:
            series_list.append(s)

    if series_list:
        return series_list

    for code in jq_proxies:
        rows = jq_prices_map.get(code, [])
        s = _to_series(rows, "close")
        if not s.empty:
            series_list.append(s)
    return series_list


def build_history_stats(
    config: dict[str, Any],
    jq_snap: dict[str, Any],
    macro_snap: dict[str, Any],
) -> dict[str, Any]:
    sources = macro_snap.get("sources", {})
    fred_series = sources.get("fred", {}).get("series", {})
    ratio_rows = fred_series.get("order_inv_ratio", []) if isinstance(fred_series, dict) else []
    ratio_s = _to_series(ratio_rows, "value")
    jgb_s = _to_series(sources.get("mof_jgb", {}).get("series", []), "value")

    ratio_pct = _percentile_15y(ratio_s)
    ratio_last_date = ratio_s.index[-1].strftime("%Y-%m-%d") if len(ratio_s) else "unknown"
    ratio_label = (
        "expansion_late"
        if ratio_pct >= 60.0
        else ("contraction_trough" if ratio_pct <= 35.0 else "mid_cycle")
    )

    jgb_pct = _percentile_15y(jgb_s)
    jgb_last_date = jgb_s.index[-1].strftime("%Y-%m-%d") if len(jgb_s) else "unknown"
    jgb_shift = bool(jgb_pct >= 80.0 or jgb_pct <= 20.0)

    eq_yf = macro_snap.get("equities_yf", {})
    yf_prices_map = eq_yf.get("prices", {}) if isinstance(eq_yf, dict) else {}
    jq_ok = bool(jq_snap.get("ok"))
    jq_prices_map = jq_snap.get("prices", {}) if (jq_ok and isinstance(jq_snap.get("prices"), dict)) else {}

    sector_backtest: dict[str, Any] = {}
    weekly_obs_counts: list[int] = []

    for sec in config["sectors"]:
        proxy_series = _resolve_sector_series(sec, yf_prices_map, jq_prices_map)
        if not proxy_series:
            sector_backtest[sec["id"]] = {
                "horizon_20d": {"n": 0, "median_ret_pct": 0.0, "win_rate": 0.0, "max_dd_pct": 0.0},
                "horizon_60d": {"n": 0, "median_ret_pct": 0.0, "win_rate": 0.0, "max_dd_pct": 0.0},
            }
            continue
        df_px = pd.concat(proxy_series, axis=1).ffill().dropna()
        if df_px.empty:
            sector_backtest[sec["id"]] = {
                "horizon_20d": {"n": 0, "median_ret_pct": 0.0, "win_rate": 0.0, "max_dd_pct": 0.0},
                "horizon_60d": {"n": 0, "median_ret_pct": 0.0, "win_rate": 0.0, "max_dd_pct": 0.0},
            }
            continue
        synth_close = (1.0 + df_px.pct_change().fillna(0.0).mean(axis=1)).cumprod() * 100.0
        weekly_close = synth_close.resample("W-FRI").last().dropna()
        weekly_obs_counts.append(int(len(weekly_close)))
        sector_backtest[sec["id"]] = {
            "horizon_20d": _forward_stats(synth_close, 20),
            "horizon_60d": _forward_stats(synth_close, 60),
        }

    return {
        "meta": {
            "system": "cyclical-jp",
            "generated_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            "lookback_long_years": 15,
            "sample_counts": {
                "monthly_macro_obs": int(len(ratio_s)),
                "weekly_sector_obs": int(max(weekly_obs_counts) if weekly_obs_counts else 0),
            },
        },
        "macro_regimes": {
            "order_inv_ratio_series_meta": {
                "series_id": "AMTMNO/AMTMTI",
                "last_obs_date": ratio_last_date,
                "percentile_15y": ratio_pct,
                "regime_label": ratio_label,
            },
            "jgb_10y_regime": {
                "last_obs_date": jgb_last_date,
                "percentile_15y": jgb_pct,
                "regime_shift_flag": jgb_shift,
            },
        },
        "sector_backtest": sector_backtest,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate weekly history_stats.json.")
    parser.add_argument("--config", type=Path, default=ROOT / "config/jp_sectors.json")
    parser.add_argument("--jquants", type=Path, default=ROOT / "data/raw/jquants_snapshot.json")
    parser.add_argument("--macro", type=Path, default=ROOT / "data/raw/macro_snapshot.json")
    parser.add_argument("--out", type=Path, default=ROOT / "data/history_stats.json")
    args = parser.parse_args()

    try:
        config = load_and_validate_config(args.config)
        jq_snap = json.loads(args.jquants.read_text(encoding="utf-8")) if args.jquants.exists() else {}
        macro_snap = json.loads(args.macro.read_text(encoding="utf-8")) if args.macro.exists() else {}
        payload = build_history_stats(config, jq_snap, macro_snap)
        validate_history_stats_json(payload)
        atomic_write_json(args.out, payload, allow_nan=False)
        print(f"[OK] wrote {args.out}")
        return EXIT_OK
    except ContractError as exc:
        print(f"[CONTRACT ERROR] {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except Exception as exc:
        print(f"[HISTORY ERROR] {exc}", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
