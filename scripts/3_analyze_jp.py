"""Analyze yfinance primary equities + J-Quants 12w supplement into sector metrics."""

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

from scripts.utils.indicators import (  # noqa: E402
    calc_lower_wick_ratio,
    calc_ma,
    calc_percentile_rank,
    calc_rrg,
)
from scripts.utils.io_schema import (  # noqa: E402
    ContractError,
    EXIT_COLLECT,
    EXIT_CONFIG,
    EXIT_OK,
    atomic_write_json,
    load_and_validate_config,
)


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


def _extract_jq_benchmark_rows(jq_snap: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    bm = jq_snap.get("benchmark")
    if isinstance(bm, list):
        code = str(jq_snap.get("benchmark_code") or "13060")
        return [r for r in bm if isinstance(r, dict)], code
    if isinstance(bm, dict):
        code = str(bm.get("code") or jq_snap.get("benchmark_code") or "13060")
        rows = bm.get("rows")
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)], code
    return [], str(jq_snap.get("benchmark_code") or "13060")


def _summarize_jq_diagnostics(jq_snap: dict[str, Any]) -> dict[str, Any]:
    diag = jq_snap.get("diagnostics")
    if not isinstance(diag, dict):
        return {"count": 0, "categories": []}
    categories = sorted(
        {
            str(v.get("category"))
            for v in diag.values()
            if isinstance(v, dict) and v.get("category")
        }
    )
    return {"count": len(diag), "categories": categories}


def _to_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return int(num)


def _calc_trigger_stats(series: pd.Series, direction: str) -> dict[str, Any]:
    s = series.dropna()
    if len(s) < 21:
        return {"available": False, "above_ma20": False, "regime_ok": False, "chg_20d_pct": 0.0, "val": 0.0}
    ma20 = calc_ma(s, 20)
    latest = float(s.iloc[-1])
    latest_ma20 = float(ma20.iloc[-1]) if pd.notna(ma20.iloc[-1]) else latest
    prev20 = float(s.iloc[-21])
    chg_pct = ((latest - prev20) / abs(prev20) * 100.0) if prev20 != 0 else 0.0

    raw_above = latest >= latest_ma20
    raw_chg_ok = chg_pct >= 0.0
    if direction == "down":
        above_ok = not raw_above
        regime_ok = not raw_chg_ok
    else:
        above_ok = raw_above
        regime_ok = raw_chg_ok

    return {
        "available": True,
        "val": round(latest, 4),
        "chg_20d_pct": round(float(chg_pct), 2),
        "above_ma20": bool(above_ok),
        "regime_ok": bool(regime_ok),
    }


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
            if float(r.get("high", 0.0) or 0.0) > 0:
                merged[d]["high"] = float(r["high"])
            if float(r.get("low", 0.0) or 0.0) > 0:
                merged[d]["low"] = float(r["low"])
            if float(r.get("open", 0.0) or 0.0) > 0:
                merged[d]["open"] = float(r["open"])
    return [merged[k] for k in sorted(merged.keys())]


def _detect_sell_climax(proxy_rows_list: list[list[dict[str, Any]]]) -> tuple[bool, int]:
    day_hits = [0, 0, 0]
    for rows in proxy_rows_list:
        if len(rows) < 23:
            continue
        df = pd.DataFrame(rows).sort_values("date").tail(25).reset_index(drop=True)
        turnovers = pd.to_numeric(df["turnover"], errors="coerce").fillna(0.0)
        opens = pd.to_numeric(df["open"], errors="coerce").fillna(0.0)
        highs = pd.to_numeric(df["high"], errors="coerce").fillna(0.0)
        lows = pd.to_numeric(df["low"], errors="coerce").fillna(0.0)
        closes = pd.to_numeric(df["close"], errors="coerce").fillna(0.0)

        for offset in range(3):
            idx = len(df) - 3 + offset
            if idx < 20:
                continue
            avg20 = float(turnovers.iloc[idx - 20 : idx].mean())
            rvol_ok = avg20 > 0 and float(turnovers.iloc[idx]) >= avg20 * 1.8
            bullish = float(closes.iloc[idx]) > float(opens.iloc[idx])
            wick_ratio = calc_lower_wick_ratio(
                float(opens.iloc[idx]),
                float(highs.iloc[idx]),
                float(lows.iloc[idx]),
                float(closes.iloc[idx]),
            )
            if rvol_ok and (bullish or wick_ratio > 0.5):
                day_hits[offset] += 1

    qualifying_days = sum(1 for h in day_hits if h >= 2)
    return qualifying_days >= 2, qualifying_days


def _calc_yf_external_proxy(macro_series_map: dict[str, pd.Series]) -> dict[str, Any]:
    keys = ("copper", "sox", "taiwan", "bdry")
    chgs: list[float] = []
    above_cnt = 0
    used = 0
    for k in keys:
        st = _calc_trigger_stats(macro_series_map.get(k, pd.Series(dtype=float)), "up")
        if st["available"]:
            used += 1
            chgs.append(float(st["chg_20d_pct"]))
            if st["above_ma20"]:
                above_cnt += 1
    if used == 0:
        return {"score": 0.0, "avg_chg_20d_pct": 0.0, "above_ma20_ratio": 0.0, "used_count": 0}
    avg_chg = float(np.mean(chgs))
    score = float(np.clip(avg_chg / 10.0, -1.0, 1.0))
    return {
        "score": round(score, 3),
        "avg_chg_20d_pct": round(avg_chg, 2),
        "above_ma20_ratio": round(above_cnt / used, 2),
        "used_count": used,
    }


def analyze(config: dict[str, Any], jq_snap: dict[str, Any], macro_snap: dict[str, Any]) -> dict[str, Any]:
    eq_yf = macro_snap.get("equities_yf", {})
    yf_bench = eq_yf.get("benchmark", [])
    jq_ok = bool(jq_snap.get("ok") if "ok" in jq_snap else jq_snap.get("jquants_ok"))
    jq_fallback_used = bool(jq_snap.get("fallback_used", False))
    jq_stale_days = _to_optional_int(jq_snap.get("stale_days"))
    topix_index_available = bool(jq_snap.get("topix_index_available", False))
    jq_diag_summary = _summarize_jq_diagnostics(jq_snap)

    jq_bench_rows, jq_bench_code = _extract_jq_benchmark_rows(jq_snap)
    jq_bench = jq_bench_rows if (jq_ok or jq_fallback_used) else []

    bench_series = _series_from_rows(yf_bench or jq_bench, "close")
    if bench_series.empty:
        raise ContractError("benchmark series is empty")

    as_of_date = str(bench_series.index[-1].strftime("%Y-%m-%d"))
    sources = macro_snap.get("sources", {})
    mof_src = sources.get("mof_jgb", {})
    fred_src = sources.get("fred", {})
    estat_src = sources.get("meti_iip", {})
    yf_src = sources.get("yfinance", {})

    macro_series_map: dict[str, pd.Series] = {}
    mof_s = _series_from_rows(mof_src.get("series", []), "value")
    if not mof_s.empty:
        macro_series_map["jgb_10y"] = mof_s

    yf_series_raw = yf_src.get("series", {})
    if isinstance(yf_series_raw, dict):
        for k, rows in yf_series_raw.items():
            s = _series_from_rows(rows, "value")
            if not s.empty:
                macro_series_map[k] = s

    fred_series_raw = fred_src.get("series", {})
    ratio_s = (
        _series_from_rows(fred_series_raw.get("order_inv_ratio", []), "value")
        if isinstance(fred_series_raw, dict)
        else pd.Series(dtype=float)
    )

    estat_s = _series_from_rows(estat_src.get("series", []), "value")

    yf_prices_map = eq_yf.get("prices", {})
    jq_prices_map = jq_snap.get("prices", {}) if (jq_ok or jq_fallback_used) else {}
    fund_map = jq_snap.get("fundamentals", {}) if (jq_ok or jq_fallback_used) else {}

    sectors_out: list[dict[str, Any]] = []
    for sec in config["sectors"]:
        yf_proxies = sec.get("yf_proxies", [])
        jq_proxies = sec.get("proxies", [])
        aligned_closes: list[pd.Series] = []
        proxy_rows_list: list[list[dict[str, Any]]] = []
        pbr_vals: list[float] = []

        for idx_p, tk in enumerate(yf_proxies):
            jq_code = jq_proxies[idx_p] if idx_p < len(jq_proxies) else ""
            yf_rows = yf_prices_map.get(tk, [])
            jq_rows = jq_prices_map.get(jq_code, [])
            merged_rows = _merge_jq_tail_turnover(yf_rows, jq_rows) if yf_rows else jq_rows
            proxy_rows_list.append(merged_rows)

            s = _series_from_rows(merged_rows, "close")
            if not s.empty:
                aligned_closes.append(s)
                bps = float(fund_map.get(jq_code, {}).get("bps", 0.0) or 0.0)
                latest_px = float(s.iloc[-1])
                if bps > 0 and latest_px > 0:
                    pbr = latest_px / bps
                    if 0.05 <= pbr <= 30.0:
                        pbr_vals.append(pbr)

        if not aligned_closes:
            continue

        df_px = pd.concat(aligned_closes, axis=1).reindex(bench_series.index).ffill()
        rets = df_px.pct_change().fillna(0.0)
        synth_ret = rets.mean(axis=1)
        synth_index = (1.0 + synth_ret).cumprod() * 100.0
        synth_index = synth_index.reindex(bench_series.index).ffill().dropna()

        try:
            rrg = calc_rrg(synth_index, bench_series, window=60)
        except Exception:
            rrg = {"rs_ratio": 100.0, "rs_momentum": 100.0, "quadrant": "Lagging"}

        tail_60 = synth_index.tail(60)
        range_12w_pct = calc_percentile_rank(tail_60, len(tail_60)) if len(tail_60) >= 2 else 50.0
        pbr_estimated = len(pbr_vals) == 0
        avg_pbr = float(np.median(pbr_vals)) if pbr_vals else 1.25

        trigger_results: list[dict[str, Any]] = []
        for trig in sec["triggers"]:
            key = trig["key"]
            weight = float(trig["weight"])
            direction = trig["direction"]
            series = macro_series_map.get(key, pd.Series(dtype=float))
            stats = _calc_trigger_stats(series, direction=direction)
            stats["key"] = key
            stats["weight"] = weight
            stats["direction"] = direction
            trigger_results.append(stats)

        sell_climax, climax_days = _detect_sell_climax(proxy_rows_list)

        sectors_out.append(
            {
                "id": sec["id"],
                "name": sec["name"],
                "proxy_names": sec["proxy_names"],
                "trigger_label": sec["trigger_label"],
                "synth_ret_20d_pct": round(float((synth_index.iloc[-1] / synth_index.iloc[-21] - 1.0) * 100.0), 2)
                if len(synth_index) >= 21
                else 0.0,
                "rrg": rrg,
                "pbr_metrics": {
                    "avg_pbr": round(avg_pbr, 2),
                    "range_12w_pct": round(float(range_12w_pct), 1),
                    "pbr_estimated": pbr_estimated,
                },
                "trigger_metrics": trigger_results,
                "sell_climax_detail": {
                    "sell_climax": bool(sell_climax),
                    "qualifying_days": int(climax_days),
                },
            }
        )

    usdjpy_s = macro_series_map.get("usdjpy", pd.Series(dtype=float))
    jgb_s = macro_series_map.get("jgb_10y", pd.Series(dtype=float))
    tw_s = macro_series_map.get("taiwan", pd.Series(dtype=float))

    def _bar_entry(s: pd.Series, is_bp: bool = False) -> dict[str, Any]:
        s = s.dropna()
        if len(s) < 21:
            val = float(s.iloc[-1]) if len(s) else 0.0
            return {
                "val": round(val, 3),
                "chg_20d_bp" if is_bp else "chg_20d_pct": 0.0,
                "above_ma20": False,
            }
        val = float(s.iloc[-1])
        ma20 = float(calc_ma(s, 20).iloc[-1])
        prev20 = float(s.iloc[-21])
        if is_bp:
            return {
                "val": round(val, 3),
                "chg_20d_bp": round((val - prev20) * 100.0, 1),
                "above_ma20": bool(val >= ma20),
            }
        pct = ((val - prev20) / abs(prev20) * 100.0) if prev20 != 0 else 0.0
        return {"val": round(val, 2), "chg_20d_pct": round(pct, 2), "above_ma20": bool(val >= ma20)}

    ext_proxy = _calc_yf_external_proxy(macro_series_map)

    ratio_val = round(float(ratio_s.iloc[-1]), 3) if len(ratio_s) else 1.0
    ratio_prev = float(ratio_s.iloc[-2]) if len(ratio_s) >= 2 else ratio_val
    if ext_proxy["used_count"] > 0:
        if ext_proxy["avg_chg_20d_pct"] >= 1.5:
            phase = f"外需日次改善({ext_proxy['avg_chg_20d_pct']:+.1f}%)"
        elif ext_proxy["avg_chg_20d_pct"] <= -1.5:
            phase = f"外需日次減速({ext_proxy['avg_chg_20d_pct']:+.1f}%)"
        else:
            phase = f"外需日次横ばい({ext_proxy['avg_chg_20d_pct']:+.1f}%)"
    elif ratio_val > ratio_prev + 0.002:
        phase = "在庫調整末期〜積み増し初期"
    elif ratio_val < ratio_prev - 0.002:
        phase = "在庫積み上がり・警戒"
    else:
        phase = "横ばい・移行期"

    fred_stale = int(fred_src.get("stale_days", 9999))
    fred_anomaly = bool(fred_src.get("ratio_anomaly", False))

    if len(estat_s) >= 2:
        iip_val = round(float(estat_s.iloc[-1]), 1)
        iip_prev = float(estat_s.iloc[-2])
        iip_mom_pct = round(((iip_val - iip_prev) / abs(iip_prev) * 100.0), 2) if iip_prev != 0 else 0.0
        jp_iip = {
            "available": True,
            "val": iip_val,
            "mom_pct": iip_mom_pct,
            "last_obs_date": estat_src.get("last_obs_date"),
        }
    else:
        jp_iip = {
            "available": False,
            "val": None,
            "mom_pct": 0.0,
            "last_obs_date": estat_src.get("last_obs_date"),
            "status": "ID未設定" if estat_src.get("skipped") else "取得待ち",
        }

    macro_summary = {
        "usdjpy": _bar_entry(usdjpy_s, is_bp=False),
        "jgb_10y": _bar_entry(jgb_s, is_bp=True),
        "taiwan_idx": _bar_entry(tw_s, is_bp=False),
        "order_inv_ratio": {
            "val": ratio_val,
            "phase": phase,
            "last_obs_date": fred_src.get("last_obs_date"),
            "stale": fred_stale > 105,
            "anomaly": fred_anomaly,
            "yf_proxy": ext_proxy,
        },
        "jp_iip": jp_iip,
    }

    yf_missing_all = sorted(set(yf_src.get("missing", [])) | set(eq_yf.get("missing", [])))
    data_status = {
        "jquants_ok": bool(eq_yf.get("ok") or jq_ok),
        "mof_stale_days": int(mof_src.get("stale_days", 9999)),
        "fred_stale_days": fred_stale,
        "estat_ok": bool(estat_src.get("ok")),
        "yfinance_missing": yf_missing_all,
        "jq_fallback_used": jq_fallback_used,
        "jq_stale_days": jq_stale_days,
        "jq_benchmark_code": jq_bench_code,
        "topix_index_available": topix_index_available,
        "jq_diagnostics": jq_diag_summary,
        "fallback_used": bool(
            (not jq_ok)
            or jq_fallback_used
            or bool(jq_snap.get("missing_codes"))
            or mof_src.get("fallback_used", False)
            or fred_src.get("fallback_used", False)
            or yf_src.get("fallback_used", False)
        ),
    }

    return {
        "as_of_date": as_of_date,
        "macro_summary": macro_summary,
        "data_status": data_status,
        "order_inv_delta": round(float(ratio_val - ratio_prev), 4),
        "taiwan_above_ma20": bool(macro_summary["taiwan_idx"]["above_ma20"]),
        "sectors": sectors_out,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze snapshots into intermediate metrics.")
    parser.add_argument("--config", type=Path, default=ROOT / "config/jp_sectors.json")
    parser.add_argument("--jquants", type=Path, default=ROOT / "data/raw/jquants_snapshot.json")
    parser.add_argument("--macro", type=Path, default=ROOT / "data/raw/macro_snapshot.json")
    parser.add_argument("--out", type=Path, default=ROOT / "data/calc/analyzed_metrics.json")
    args = parser.parse_args()

    try:
        config = load_and_validate_config(args.config)
    except ContractError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return EXIT_CONFIG

    try:
        jq_snap = json.loads(args.jquants.read_text(encoding="utf-8"))
        macro_snap = json.loads(args.macro.read_text(encoding="utf-8"))
        calc_payload = analyze(config, jq_snap, macro_snap)
        if not calc_payload["sectors"]:
            raise ContractError("no valid sectors analyzed")
        atomic_write_json(args.out, calc_payload, allow_nan=False)
        print(f"[OK] wrote {args.out} ({len(calc_payload['sectors'])} sectors)")
        return EXIT_OK
    except Exception as exc:
        print(f"[ANALYZE ERROR] {exc}", file=sys.stderr)
        return EXIT_COLLECT


if __name__ == "__main__":
    raise SystemExit(main())
