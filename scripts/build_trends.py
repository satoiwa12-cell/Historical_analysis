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

JST = timezone(timedelta(hours=9))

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
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else None


def resolve_snapshot_path(snapshot_arg: str | None, cache_dir: Path) -> Path | None:
    candidates: list[Path] = []
    if snapshot_arg:
        candidates.append(Path(snapshot_arg))
    candidates.extend([
        cache_dir / "macro_snapshot.json",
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


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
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
    parser.add_argument("--max-daily", type=int, default=180)
    parser.add_argument("--max-monthly", type=int, default=48)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    dashboard_path = Path(args.dashboard)
    output_path = Path(args.output)
    cache_dir = Path(args.cache_dir)
    snapshot_path = resolve_snapshot_path(args.snapshot, cache_dir)

    dashboard = load_json_if_exists(dashboard_path)
    snapshot = load_json_if_exists(snapshot_path)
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

    as_of_date = dash_as_of or snap_as_of or (max(latest_dates) if latest_dates else "")
    payload = {
        "schema_version": "1.0.0",
        "system": "cyclical-jp",
        "generated_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "as_of_date": as_of_date,
        "dashboard_as_of_date": dash_as_of or None,
        "snapshot_path": str(snapshot_path) if snapshot_path else None,
        "series_status": series_status,
        "macro_series": macro_series,
    }

    if args.dry_run:
        print(json.dumps({
            "snapshot_path": str(snapshot_path) if snapshot_path else None,
            "as_of_date": as_of_date,
            "series_status": series_status,
        }, ensure_ascii=False, indent=2))
        return 0

    atomic_write_json(output_path, payload)
    print(f"OK: wrote {output_path} (total_points={total_points}, snapshot={snapshot_path})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

