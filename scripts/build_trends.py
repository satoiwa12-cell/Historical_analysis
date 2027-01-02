"""Build data/trends.json with macro series, sector synthetic indices, and RRG trails."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.utils.indicators import calc_ma, calc_rrg  # noqa: E402
from scripts.utils.io_schema import (  # noqa: E402
    ContractError,
    atomic_write_json,
    load_and_validate_config,
)


def _load_json_if_exists(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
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


def _merge_jq_tail_turnover(
    yf_rows: list[dict[str, Any]],
    jq_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not jq_rows:
        return yf_rows
    merged = {str(r["date"])[:10]: dict(r) for r in yf_rows if r.get("date")}
    for r in jq_rows[-5:]:
        d = str(r.get("date", ""))[:10]
        if d in merged and float(r.get("turnover", 0.0) or 0.0) > 0:
            merged[d]["turnover"] = float(r["turnover"])
            for k in ("high", "low", "open"):
                if float(r.get(k, 0.0) or 0.0) > 0:
                    merged[d][k] = float(r[k])
    return [merged[k] for k in sorted(merged.keys())]


def _safe_rrg(sub_idx: pd.Series, bench_sub: pd.Series, window: int) -> dict[str, Any]:
    try:
        raw = calc_rrg(sub_idx, bench_sub, window=window)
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
    macro_snap: dict[str, Any],
    jq_snap: dict[str, Any] | None = None,
    *,
    max_days: int = 180,
    rrg_window: int = 60,
    trail_step: int = 5,
    trail_count: int = 8,
) -> tuple[dict[str, Any], dict[str, Any]]:
    eq_yf = macro_snap.get("equities_yf") if isinstance(macro_snap.get("equities_yf"), dict) else {}
    yf_bench = eq_yf.get("benchmark") if isinstance(eq_yf.get("benchmark"), list) else []
    bench_series = _series_from_rows(yf_bench, "close")

    meta: dict[str, Any] = {
        "benchmark_source": "equities_yf.benchmark",
        "jq_tail_merged": False,
        "rrg_window": rrg_window,
        "trail_step_days": trail_step,
        "trail_points": trail_count,
        "status": "ok",
    }

    if bench_series.empty:
        meta["status"] = "missing_benchmark"
        return {}, meta

    jq_ok = False
    jq_prices_map: dict[str, Any] = {}
    if isinstance(jq_snap, dict):
        jq_ok = bool(jq_snap.get("ok") if "ok" in jq_snap else jq_snap.get("jquants_ok"))
        jq_fallback = bool(jq_snap.get("fallback_used", False))
        if (jq_ok or jq_fallback) and isinstance(jq_snap.get("prices"), dict):
            jq_prices_map = jq_snap["prices"]
            meta["jq_tail_merged"] = True

    yf_prices_map = eq_yf.get("prices") if isinstance(eq_yf.get("prices"), dict) else {}
    sectors_cfg = config.get("sectors") if isinstance(config.get("sectors"), list) else []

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
        ma20_series = calc_ma(synth_index, 20) if len(synth_index) >= 20 else pd.Series(np.nan, index=synth_index.index)

        # 表示窓の切り出し（直近 max_days 点）
        idx_slice = synth_index.index[-max_days:]
        dates = [d.strftime("%Y-%m-%d") for d in idx_slice]
        synth_vals = [_to_finite_or_none(synth_index.loc[d], 3) for d in idx_slice]
        ma20_vals = [_to_finite_or_none(ma20_series.loc[d], 3) for d in idx_slice]
        rel_vals = [_to_finite_or_none(rel_to_bench.loc[d], 3) for d in idx_slice]

        # RRG軌跡（末尾から trail_step 刻みで trail_count 点、古い順へ整列）
        trail: list[dict[str, Any]] = []
        n_total = len(synth_index)
        if n_total >= rrg_window and trail_count > 0 and trail_step > 0:
            sample_positions: list[int] = []
            pos = n_total - 1
            while pos >= rrg_window - 1 and len(sample_positions) < trail_count:
                sample_positions.append(pos)
                pos -= trail_step
            for p in reversed(sample_positions):
                sub_idx = synth_index.iloc[: p + 1]
                sub_bench = bench_aligned.iloc[: p + 1]
                rrg_pt = _safe_rrg(sub_idx, sub_bench, window=rrg_window)
                trail.append(
                    {
                        "date": synth_index.index[p].strftime("%Y-%m-%d"),
                        "rs_ratio": rrg_pt["rs_ratio"],
                        "rs_momentum": rrg_pt["rs_momentum"],
                        "quadrant": rrg_pt["quadrant"],
                    }
                )

        latest_rrg = trail[-1] if trail else _safe_rrg(synth_index, bench_aligned, window=rrg_window)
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


def _build_macro_section(dashboard: dict[str, Any] | None, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """既存 macro セクション構築フック（実リポジトリの既存ロジックに合わせて置換/併用）。"""
    macro_bar = dashboard.get("macro_bar") if isinstance(dashboard, dict) else {}
    if isinstance(macro_bar, dict) and macro_bar:
        return macro_bar
    sources = snapshot.get("sources") if isinstance(snapshot, dict) else {}
    return sources if isinstance(sources, dict) else {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Build trends.json for macro & sector trajectories.")
    parser.add_argument("--dashboard", type=Path, default=ROOT / "data/dashboard.json")
    parser.add_argument("--snapshot", type=Path, default=ROOT / "data/raw/macro_snapshot.json")
    parser.add_argument("--output", type=Path, default=ROOT / "data/trends.json")
    parser.add_argument("--config", type=Path, default=ROOT / "config/jp_sectors.json")
    parser.add_argument("--jquants", type=Path, default=ROOT / "data/raw/jquants_snapshot.json")
    parser.add_argument("--trail-step", type=int, default=5)
    parser.add_argument("--trail-count", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    prev_trends = _load_json_if_exists(args.output) or {}
    dashboard = _load_json_if_exists(args.dashboard)
    snapshot = _load_json_if_exists(args.snapshot)
    jq_snap = _load_json_if_exists(args.jquants)

    try:
        config = load_and_validate_config(args.config)
    except ContractError as exc:
        print(f"[WARN] config load failed ({exc}); preserving existing sectors", file=sys.stderr)
        config = {"sectors": []}

    new_sectors, sectors_meta = (
        build_sector_trends(
            config,
            snapshot,
            jq_snap,
            trail_step=max(1, args.trail_step),
            trail_count=max(0, args.trail_count),
        )
        if snapshot
        else ({}, {"status": "missing_snapshot"})
    )

    if new_sectors:
        sectors_final = new_sectors
    else:
        prev_sectors = prev_trends.get("sectors")
        sectors_final = prev_sectors if isinstance(prev_sectors, dict) else {}
        sectors_meta["status"] = "preserved" if sectors_final else sectors_meta.get("status", "empty")

    macro_prev = prev_trends.get("macro") if isinstance(prev_trends.get("macro"), dict) else {}
    macro_new = _build_macro_section(dashboard, snapshot)
    macro_final = macro_new if macro_new else macro_prev

    as_of_date = (
        (dashboard or {}).get("meta", {}).get("as_of_date")
        or (snapshot or {}).get("as_of_date")
        or prev_trends.get("as_of_date")
        or ""
    )

    payload = {
        "schema_version": "1.1.0",
        "as_of_date": as_of_date,
        "macro": macro_final,
        "sectors_meta": sectors_meta,
        "sectors": sectors_final,
    }

    if args.dry_run:
        summary = {
            "dry_run": True,
            "as_of_date": as_of_date,
            "sectors_meta": sectors_meta,
            "sector_count": len(sectors_final),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    atomic_write_json(args.output, payload, allow_nan=False)
    total_pts = sum(len(v.get("dates", [])) for v in sectors_final.values() if isinstance(v, dict))
    print(f"OK: wrote {args.output} (sectors={len(sectors_final)}, total_points={total_pts}, status={sectors_meta.get('status')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
