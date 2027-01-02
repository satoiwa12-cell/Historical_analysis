#!/usr/bin/env python3
"""Build data/trends.json for the cyclical-jp Trends tab without touching core outputs."""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SERIES_SPECS: dict[str, dict[str, Any]] = {
    "usdjpy": {"label": "USD/JPY", "unit": "", "cadence": "daily", "limit_key": "daily"},
    "jgb_10y": {"label": "10年国債利回り(MOF)", "unit": "%", "cadence": "daily", "limit_key": "daily"},
    "taiwan_idx": {"label": "台湾加権", "unit": "", "cadence": "daily", "limit_key": "daily"},
    "order_inv_ratio": {"label": "米受注/在庫比(FRED)", "unit": "", "cadence": "monthly", "limit_key": "monthly"},
    "jp_iip": {"label": "国内製造業(e-Stat)", "unit": "", "cadence": "monthly", "limit_key": "monthly"},
}


def load_json_if_exists(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def resolve_snapshot_path(snapshot_arg: str | None, cache_dir: Path) -> Path | None:
    candidates: list[Path] = []
    if snapshot_arg:
        candidates.append(Path(snapshot_arg))
    candidates.extend([
        cache_dir / "macro_snapshot.json",
        Path("data/raw/macro_snapshot.json"),
        Path("artifacts/macro_snapshot.json"),
        Path("data/macro_snapshot.json"),
    ])
    for p in candidates:
        if p.exists() and p.is_file():
            return p
    return None


def extract_dashboard_as_of(dashboard: dict[str, Any] | None) -> str:
    if not dashboard:
        return ""
    meta = dashboard.get("meta")
    if isinstance(meta, dict) and meta.get("as_of_date"):
        return str(meta["as_of_date"])[:10]
    if dashboard.get("as_of_date"):
        return str(dashboard["as_of_date"])[:10]
    return ""


def normalize_points(raw_points: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    by_date: dict[str, float] = {}
    for row in raw_points:
        if not isinstance(row, dict):
            continue
        date_str = str(row.get("date") or "")[:10]
        val = row.get("value")
        if len(date_str) != 10 or not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        fval = float(val)
        if not math.isfinite(fval):
            continue
        by_date[date_str] = fval
    sorted_dates = sorted(by_date.keys())[-limit:]
    return [{"date": d, "value": round(by_date[d], 6)} for d in sorted_dates]


def attach_ma20(points: list[dict[str, Any]], cadence: str) -> list[dict[str, Any]]:
    if cadence != "daily":
        return [{**p, "ma20": None} for p in points]
    out: list[dict[str, Any]] = []
    window: list[float] = []
    for p in points:
        v = p["value"]
        window.append(v)
        if len(window) > 20:
            window.pop(0)
        ma20 = round(sum(window) / len(window), 6) if len(window) == 20 else None
        out.append({**p, "ma20": ma20})
    return out


def fetch_from_snapshot(metric: str, snapshot: dict[str, Any] | None) -> tuple[list[dict[str, Any]], str]:
    sources = (snapshot or {}).get("sources")
    if not isinstance(sources, dict):
        return [], "missing"

    if metric == "usdjpy":
        rows = ((sources.get("yfinance") or {}).get("series") or {}).get("usdjpy")
        return (rows if isinstance(rows, list) else []), "snapshot:yfinance.usdjpy"

    if metric == "taiwan_idx":
        rows = ((sources.get("yfinance") or {}).get("series") or {}).get("taiwan")
        return (rows if isinstance(rows, list) else []), "snapshot:yfinance.taiwan"

    if metric == "jgb_10y":
        rows = (sources.get("mof_jgb") or {}).get("series")
        return (rows if isinstance(rows, list) else []), "snapshot:mof_jgb"

    if metric == "order_inv_ratio":
        rows = ((sources.get("fred") or {}).get("series") or {}).get("order_inv_ratio")
        return (rows if isinstance(rows, list) else []), "snapshot:fred.order_inv_ratio"

    if metric == "jp_iip":
        meti = sources.get("meti_iip") or {}
        if meti.get("ok") is False:
            return [], "snapshot:meti_iip_not_ok"
        rows = meti.get("series")
        return (rows if isinstance(rows, list) else []), "snapshot:meti_iip"

    return [], "missing"


def fetch_from_dashboard_fallback(metric: str, dashboard: dict[str, Any] | None, as_of: str) -> tuple[list[dict[str, Any]], str]:
    macro_bar = (dashboard or {}).get("macro_bar") or {}
    snap = macro_bar.get(metric) or {}
    if metric == "jp_iip" and snap.get("available") is False:
        return [], "unavailable"
    val = snap.get("val")
    d = str(snap.get("last_obs_date") or as_of)[:10]
    if len(d) == 10 and isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return [{"date": d, "value": float(val)}], "dashboard_snapshot"
    return [], "missing"


def calc_lag_days(ref_date: str, last_date: str | None) -> int | None:
    if not ref_date or not last_date:
        return None
    try:
        return (date.fromisoformat(ref_date[:10]) - date.fromisoformat(last_date[:10])).days
    except ValueError:
        return None


def calc_dashboard_diff(metric: str, last_val: float | None, dashboard: dict[str, Any] | None) -> float | None:
    if last_val is None or not dashboard:
        return None
    macro_bar = dashboard.get("macro_bar")
    if not isinstance(macro_bar, dict):
        return None
    snap = macro_bar.get(metric)
    if not isinstance(snap, dict):
        return None
    bar_val = snap.get("val")
    if isinstance(bar_val, (int, float)) and not isinstance(bar_val, bool) and math.isfinite(float(bar_val)):
        return round(last_val - float(bar_val), 6)
    return None


def _to_finite_or_none(val: Any, digits: int = 4) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, digits)


def _series_from_rows(rows: list[dict[str, Any]], value_key: str = "close") -> pd.Series:
    if not rows:
        return pd.Series(dtype=float)
    df = pd.DataFrame(rows)
    if "date" not in df.columns or value_key not in df.columns:
        return pd.Series(dtype=float)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df[value_key] = pd.to_numeric(df[value_key], errors="coerce")
    df = df.dropna(subset=["date", value_key]).sort_values("date")
    df = df.drop_duplicates(subset=["date"], keep="last")
    return pd.Series(df[value_key].to_numpy(dtype=float), index=df["date"])


def _merge_jq_tail_turnover(yf_rows: list[dict[str, Any]], jq_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not jq_rows:
        return yf_rows
    merged = {str(r["date"])[:10]: dict(r) for r in yf_rows if isinstance(r, dict) and r.get("date")}
    for r in jq_rows[-5:]:
        if not isinstance(r, dict):
            continue
        d = str(r.get("date", ""))[:10]
        if d in merged and float(r.get("turnover", 0.0) or 0.0) > 0:
            merged[d]["turnover"] = float(r["turnover"])
            for k in ("high", "low", "open"):
                if float(r.get(k, 0.0) or 0.0) > 0:
                    merged[d][k] = float(r[k])
    return [merged[k] for k in sorted(merged.keys())]


def _load_indicators_funcs() -> tuple[Any, Any]:
    try:
        from scripts.utils.indicators import calc_ma, calc_rrg
        return calc_ma, calc_rrg
    except Exception:
        def _fallback_ma(series: pd.Series, window: int = 20) -> pd.Series:
            return series.rolling(window=window, min_periods=window).mean()

        def _fallback_rrg(sub_idx: pd.Series, bench_sub: pd.Series, window: int = 60) -> dict[str, Any]:
            ratio = (sub_idx / bench_sub.replace(0.0, np.nan)) * 100.0
            rs_ma = ratio.rolling(window=window, min_periods=max(10, window // 2)).mean()
            rs_ratio = (ratio / rs_ma.replace(0.0, np.nan)) * 100.0
            rs_mom = (rs_ratio / rs_ratio.shift(10).replace(0.0, np.nan)) * 100.0
            r_val = float(rs_ratio.iloc[-1]) if len(rs_ratio) and pd.notna(rs_ratio.iloc[-1]) else 100.0
            m_val = float(rs_mom.iloc[-1]) if len(rs_mom) and pd.notna(rs_mom.iloc[-1]) else 100.0
            if r_val >= 100 and m_val >= 100:
                quad = "Leading"
            elif r_val < 100 and m_val >= 100:
                quad = "Improving"
            elif r_val >= 100 and m_val < 100:
                quad = "Weakening"
            else:
                quad = "Lagging"
            return {"rs_ratio": r_val, "rs_momentum": m_val, "quadrant": quad}

        return _fallback_ma, _fallback_rrg


def _safe_rrg(calc_rrg_fn: Any, sub_idx: pd.Series, bench_sub: pd.Series, window: int) -> dict[str, Any]:
    try:
        raw = calc_rrg_fn(sub_idx, bench_sub, window=window)
        if isinstance(raw, dict):
            ratio = _to_finite_or_none(raw.get("rs_ratio"), 3)
            mom = _to_finite_or_none(raw.get("rs_momentum"), 3)
            quad = str(raw.get("quadrant") or "Lagging")
            if ratio is not None and mom is not None:
                return {"rs_ratio": ratio, "rs_momentum": mom, "quadrant": quad}
    except Exception:
        pass
    return {"rs_ratio": 100.0, "rs_momentum": 100.0, "quadrant": "Lagging"}


def build_sector_trends(
    config: dict[str, Any],
    macro_snap: dict[str, Any] | None,
    jq_snap: dict[str, Any] | None = None,
    *,
    max_days: int = 180,
    rrg_window: int = 60,
    trail_step: int = 5,
    trail_count: int = 8,
) -> tuple[dict[str, Any], dict[str, Any]]:
    meta: dict[str, Any] = {
        "benchmark_source": "equities_yf.benchmark",
        "jq_tail_merged": False,
        "rrg_window": rrg_window,
        "trail_step_days": trail_step,
        "trail_points": trail_count,
        "status": "ok",
    }
    if not isinstance(macro_snap, dict):
        meta["status"] = "missing_snapshot"
        return {}, meta

    eq_yf = macro_snap.get("equities_yf") if isinstance(macro_snap.get("equities_yf"), dict) else {}
    yf_bench = eq_yf.get("benchmark") if isinstance(eq_yf.get("benchmark"), list) else []
    bench_series = _series_from_rows(yf_bench, "close")
    if bench_series.empty:
        meta["status"] = "missing_benchmark"
        return {}, meta

    jq_prices_map: dict[str, Any] = {}
    if isinstance(jq_snap, dict):
        jq_ok = bool(jq_snap.get("ok") if "ok" in jq_snap else jq_snap.get("jquants_ok"))
        jq_fallback = bool(jq_snap.get("fallback_used", False))
        if (jq_ok or jq_fallback) and isinstance(jq_snap.get("prices"), dict):
            jq_prices_map = jq_snap["prices"]
            meta["jq_tail_merged"] = True

    yf_prices_map = eq_yf.get("prices") if isinstance(eq_yf.get("prices"), dict) else {}
    sectors_cfg = config.get("sectors") if isinstance(config.get("sectors"), list) else []
    calc_ma_fn, calc_rrg_fn = _load_indicators_funcs()

    sectors_out: dict[str, Any] = {}
    for sec in sectors_cfg:
        if not isinstance(sec, dict):
            continue
        sec_id = str(sec.get("id") or "")
        if not sec_id:
            continue

        yf_proxies = sec.get("yf_proxies") if isinstance(sec.get("yf_proxies"), list) else []
        jq_proxies = sec.get("proxies") if isinstance(sec.get("proxies"), list) else []

        aligned_closes: list[pd.Series] = []
        for idx_p, tk in enumerate(yf_proxies):
            jq_code = jq_proxies[idx_p] if idx_p < len(jq_proxies) else ""
            yf_rows = yf_prices_map.get(tk, [])
            jq_rows = jq_prices_map.get(jq_code, []) if meta["jq_tail_merged"] else []
            merged_rows = _merge_jq_tail_turnover(yf_rows, jq_rows) if yf_rows else jq_rows
            s = _series_from_rows(merged_rows, "close")
            if not s.empty:
                aligned_closes.append(s)

        if not aligned_closes:
            continue

        df_px = pd.concat(aligned_closes, axis=1).reindex(bench_series.index).ffill()
        rets = df_px.pct_change().fillna(0.0)
        synth_ret = rets.mean(axis=1)
        synth_index = ((1.0 + synth_ret).cumprod() * 100.0).reindex(bench_series.index).ffill().dropna()
        if synth_index.empty:
            continue

        bench_aligned = bench_series.reindex(synth_index.index).ffill()
        rel_to_bench = (synth_index / bench_aligned.replace(0.0, np.nan)) * 100.0
        ma20_series = calc_ma_fn(synth_index, 20) if len(synth_index) >= 20 else pd.Series(np.nan, index=synth_index.index)

        idx_slice = synth_index.index[-max_days:]
        dates = [d.strftime("%Y-%m-%d") for d in idx_slice]
        synth_vals = [_to_finite_or_none(synth_index.loc[d], 3) for d in idx_slice]
        ma20_vals = [_to_finite_or_none(ma20_series.loc[d], 3) for d in idx_slice]
        rel_vals = [_to_finite_or_none(rel_to_bench.loc[d], 3) for d in idx_slice]

        trail: list[dict[str, Any]] = []
        n_total = len(synth_index)
        if n_total >= rrg_window and trail_count > 0 and trail_step > 0:
            sample_positions: list[int] = []
            pos = n_total - 1
            while pos >= rrg_window - 1 and len(sample_positions) < trail_count:
                sample_positions.append(pos)
                pos -= trail_step
            for p in reversed(sample_positions):
                start_p = max(0, p + 1 - rrg_window * 3)
                rrg_pt = _safe_rrg(
                    calc_rrg_fn,
                    synth_index.iloc[start_p : p + 1],
                    bench_aligned.iloc[start_p : p + 1],
                    window=rrg_window,
                )
                trail.append({
                    "date": synth_index.index[p].strftime("%Y-%m-%d"),
                    "rs_ratio": rrg_pt["rs_ratio"],
                    "rs_momentum": rrg_pt["rs_momentum"],
                    "quadrant": rrg_pt["quadrant"],
                })

        latest_rrg = trail[-1] if trail else _safe_rrg(calc_rrg_fn, synth_index, bench_aligned, window=rrg_window)
        ret_20d = (
            _to_finite_or_none((synth_index.iloc[-1] / synth_index.iloc[-21] - 1.0) * 100.0, 2)
            if len(synth_index) >= 21
            else 0.0
        )

        sectors_out[sec_id] = {
            "id": sec_id,
            "name": str(sec.get("name") or sec_id),
            "dates": dates,
            "synth_index": synth_vals,
            "ma20": ma20_vals,
            "rel_to_bench": rel_vals,
            "latest": {
                "date": dates[-1],
                "synth_index": synth_vals[-1],
                "ret_20d_pct": ret_20d,
                "rs_ratio": latest_rrg["rs_ratio"],
                "rs_momentum": latest_rrg["rs_momentum"],
                "quadrant": latest_rrg["quadrant"],
            },
            "rrg_trail": trail,
        }

    if not sectors_out:
        meta["status"] = "empty_sectors"
    return sectors_out, meta


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    with tmp_path.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build data/trends.json")
    parser.add_argument("--dashboard", default="data/dashboard.json")
    parser.add_argument("--snapshot", default=None, help="Restored macro_snapshot.json path")
    parser.add_argument("--output", default="data/trends.json")
    parser.add_argument("--cache-dir", default="data/cache")
    parser.add_argument("--config", default="config/jp_sectors.json")
    parser.add_argument("--jquants", default="data/raw/jquants_snapshot.json")
    parser.add_argument("--max-daily", type=int, default=180)
    parser.add_argument("--max-monthly", type=int, default=48)
    parser.add_argument("--trail-step", type=int, default=5)
    parser.add_argument("--trail-count", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    dashboard_path = Path(args.dashboard)
    output_path = Path(args.output)
    cache_dir = Path(args.cache_dir)
    snapshot_path = resolve_snapshot_path(args.snapshot, cache_dir)

    prev_trends = load_json_if_exists(output_path) or {}
    dashboard = load_json_if_exists(dashboard_path)
    snapshot = load_json_if_exists(snapshot_path)
    jq_snap = load_json_if_exists(Path(args.jquants))
    dash_as_of = extract_dashboard_as_of(dashboard)
    snap_as_of = str((snapshot or {}).get("as_of_date") or "")[:10]

    macro_series: dict[str, Any] = {}
    series_status: dict[str, Any] = {}
    total_points = 0
    latest_dates: list[str] = []

    for metric, spec in SERIES_SPECS.items():
        limit = args.max_daily if spec["limit_key"] == "daily" else args.max_monthly
        raw_pts, source = fetch_from_snapshot(metric, snapshot)
        if not raw_pts:
            raw_pts, source = fetch_from_dashboard_fallback(metric, dashboard, dash_as_of or snap_as_of)

        norm_pts = normalize_points(raw_pts, limit=limit)
        final_pts = attach_ma20(norm_pts, spec["cadence"])
        ok = len(final_pts) > 0
        last_date = final_pts[-1]["date"] if ok else None
        last_val = final_pts[-1]["value"] if ok else None

        if last_date:
            latest_dates.append(last_date)
        total_points += len(final_pts)

        ref_date = dash_as_of or snap_as_of or (max(latest_dates) if latest_dates else "")
        macro_series[metric] = {
            "label": spec["label"],
            "unit": spec["unit"],
            "cadence": spec["cadence"],
            "points": final_pts,
        }
        series_status[metric] = {
            "ok": ok,
            "count": len(final_pts),
            "last_date": last_date,
            "source": source,
            "lag_days": calc_lag_days(ref_date, last_date),
            "dashboard_diff": calc_dashboard_diff(metric, last_val, dashboard),
        }

    if total_points == 0:
        print("WARN: no valid trend points generated; preserving existing output.", file=sys.stderr)
        return 2

    config = load_json_if_exists(Path(args.config)) or {"sectors": []}
    new_sectors, sectors_meta = build_sector_trends(
        config,
        snapshot,
        jq_snap,
        max_days=args.max_daily,
        trail_step=max(1, args.trail_step),
        trail_count=max(0, args.trail_count),
    )
    if new_sectors:
        sectors_final = new_sectors
    else:
        prev_sectors = prev_trends.get("sectors")
        sectors_final = prev_sectors if isinstance(prev_sectors, dict) else {}
        if sectors_final:
            sectors_meta["status"] = "preserved"

    as_of_date = dash_as_of or snap_as_of or (max(latest_dates) if latest_dates else "")
    payload = {
        "schema_version": "1.1.0",
        "system": "cyclical-jp",
        "generated_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "as_of_date": as_of_date,
        "dashboard_as_of_date": dash_as_of or None,
        "snapshot_path": str(snapshot_path) if snapshot_path else None,
        "series_status": series_status,
        "macro_series": macro_series,
        "sectors_meta": sectors_meta,
        "sectors": sectors_final,
    }

    if args.dry_run:
        print(json.dumps({
            "snapshot_path": str(snapshot_path) if snapshot_path else None,
            "as_of_date": as_of_date,
            "series_status": series_status,
            "sectors_meta": sectors_meta,
            "sector_count": len(sectors_final),
        }, ensure_ascii=False, indent=2))
        return 0

    atomic_write_json(output_path, payload)
    sector_points = sum(len(v.get("dates", [])) for v in sectors_final.values() if isinstance(v, dict))
    print(
        f"OK: wrote {output_path} "
        f"(total_points={total_points}, sectors={len(sectors_final)}, sector_points={sector_points}, snapshot={snapshot_path})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
