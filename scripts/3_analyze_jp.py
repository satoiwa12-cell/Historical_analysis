import argparse
import json
import math
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


def parse_iso_date(value: Any) -> date | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def normalize_code_5d(code: Any) -> str:
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    return f"{digits}0" if len(digits) == 4 else digits


def extract_row_date(row: dict[str, Any]) -> str | None:
    for key in ("Date", "date"):
        parsed = parse_iso_date(row.get(key))
        if parsed:
            return parsed.isoformat()
    return None


def extract_close(row: dict[str, Any]) -> float | None:
    for key in ("AdjC", "AdjustmentClose", "C", "Close", "close"):
        val = to_finite_float(row.get(key))
        if val is not None and val > 0:
            return val
    return None


def extract_ohlc_turnover(row: dict[str, Any]) -> tuple[float | None, float | None, float | None, float | None, float | None]:
    o = to_finite_float(row.get("AdjO") or row.get("O") or row.get("Open"))
    h = to_finite_float(row.get("AdjH") or row.get("H") or row.get("High"))
    l = to_finite_float(row.get("AdjL") or row.get("L") or row.get("Low"))
    c = extract_close(row)
    va = to_finite_float(row.get("Va") or row.get("TurnoverValue") or row.get("Vo"))
    if va is None:
        vo = to_finite_float(row.get("AdjVo") or row.get("Vo") or row.get("Volume"))
        if vo is not None and c is not None:
            va = vo * c
    return o, h, l, c, va


def build_series_map(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_date: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        dt = extract_row_date(row)
        close = extract_close(row)
        if not dt or close is None:
            continue
        o, h, l, _, va = extract_ohlc_turnover(row)
        by_date[dt] = {"date": dt, "close": close, "open": o, "high": h, "low": l, "turnover": va}
    return by_date


def calc_pct_change(values: list[float], lag: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(lag, len(values)):
        prev = values[i - lag]
        if prev > 0:
            out[i] = (values[i] / prev) - 1.0
    return out


def calc_sma(values: list[float | None], window: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(window - 1, len(values)):
        chunk = values[i - window + 1 : i + 1]
        if all(v is not None and math.isfinite(v) for v in chunk):
            out[i] = sum(chunk) / window  # type: ignore[arg-type]
    return out


def calc_rrg(synth_closes: list[float], bench_closes: list[float], window: int = 60) -> dict[str, Any]:
    n = min(len(synth_closes), len(bench_closes))
    if n < window + 10:
        return {"rrg_ratio": 100.0, "rrg_momentum": 100.0, "rrg_quadrant": "Lagging", "valid": False}

    rel = [synth_closes[i] / bench_closes[i] for i in range(n) if bench_closes[i] > 0]
    if len(rel) < window + 10:
        return {"rrg_ratio": 100.0, "rrg_momentum": 100.0, "rrg_quadrant": "Lagging", "valid": False}

    rel_opt: list[float | None] = [x for x in rel]
    ma_short = calc_sma(rel_opt, max(5, window // 3))
    ma_long = calc_sma(rel_opt, window)

    ratios: list[float | None] = []
    for s, l in zip(ma_short, ma_long):
        if s is not None and l is not None and l > 0:
            ratios.append(100.0 * (s / l))
        else:
            ratios.append(None)

    valid_ratios = [r for r in ratios if r is not None]
    if len(valid_ratios) < 6:
        return {"rrg_ratio": 100.0, "rrg_momentum": 100.0, "rrg_quadrant": "Lagging", "valid": False}

    ratio_now = valid_ratios[-1]
    ratio_prev = valid_ratios[-5]
    mom_now = 100.0 + (ratio_now - ratio_prev)

    if ratio_now >= 100.0 and mom_now >= 100.0:
        quad = "Leading"
    elif ratio_now < 100.0 and mom_now >= 100.0:
        quad = "Improving"
    elif ratio_now >= 100.0 and mom_now < 100.0:
        quad = "Weakening"
    else:
        quad = "Lagging"

    return {
        "rrg_ratio": round(max(50.0, min(150.0, ratio_now)), 2),
        "rrg_momentum": round(max(50.0, min(150.0, mom_now)), 2),
        "rrg_quadrant": quad,
        "valid": True,
    }


def calc_range_12w_pct(closes: list[float]) -> float:
    window = closes[-60:] if len(closes) >= 60 else closes
    lo, hi = min(window), max(window)
    if hi <= lo:
        return 50.0
    pct = ((closes[-1] - lo) / (hi - lo)) * 100.0
    return round(max(0.0, min(100.0, pct)), 2)


def calc_sell_climax(code_maps: list[dict[str, dict[str, Any]]], aligned_dates: list[str]) -> dict[str, Any]:
    if len(aligned_dates) < 25:
        return {"sell_climax": False, "qualified_days": 0}

    qualified_days = 0
    for dt in aligned_dates[-3:]:
        idx = aligned_dates.index(dt)
        qual_stocks = 0
        for cmap in code_maps:
            rec = cmap.get(dt)
            if not rec:
                continue
            o, h, l, c, va = rec.get("open"), rec.get("high"), rec.get("low"), rec.get("close"), rec.get("turnover")
            if None in (o, h, l, c, va) or va <= 0:
                continue
            hist_va = [
                code_maps[0].get(d, {}).get("turnover")
                for d in aligned_dates[max(0, idx - 20) : idx]
            ]
            # 同一銘柄の過去20日平均売買代金
            stock_hist = [
                cmap[d]["turnover"]
                for d in aligned_dates[max(0, idx - 20) : idx]
                if d in cmap and cmap[d].get("turnover") is not None
            ]
            if len(stock_hist) < 5:
                continue
            avg_va = sum(stock_hist) / len(stock_hist)
            body_or_wick = c >= o
            rng = h - l
            lower_wick_ratio = ((min(o, c) - l) / rng) if rng > 0 else 0.0
            if va >= avg_va * 1.8 and (body_or_wick or lower_wick_ratio > 0.5):
                qual_stocks += 1
        if qual_stocks >= 2:
            qualified_days += 1

    return {"sell_climax": qualified_days >= 2, "qualified_days": qualified_days}


def load_sectors(config_path: Path) -> list[dict[str, Any]]:
    if not config_path.exists():
        return []
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    raw_sectors = cfg.get("sectors", {})
    items = (
        [{"id": k, **v} for k, v in raw_sectors.items() if isinstance(v, dict)]
        if isinstance(raw_sectors, dict)
        else [s for s in raw_sectors if isinstance(s, dict)]
    )
    out: list[dict[str, Any]] = []
    for sec in items:
        codes: list[str] = []
        for key in ("codes", "tickers", "proxy_codes"):
            vals = sec.get(key)
            if isinstance(vals, list):
                for raw in vals:
                    norm = normalize_code_5d(raw)
                    if norm and norm not in codes:
                        codes.append(norm)
        out.append({
            "id": str(sec.get("id") or sec.get("name") or f"sec_{len(out)+1}"),
            "name": str(sec.get("name") or sec.get("id") or "sector"),
            "codes": codes,
            "triggers": sec.get("triggers", []),
        })
    return out


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    os.replace(tmp_path, path)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Analyze J-Quants snapshot aligned to 13060 benchmark dates")
    p.add_argument("--input", default=os.environ.get("JQUANTS_OUT_PATH", "data/raw/jquants_snapshot.json"))
    p.add_argument("--config", default=os.environ.get("JP_SECTORS_CONFIG", "config/jp_sectors.json"))
    p.add_argument("--out", default=os.environ.get("ANALYZED_OUT_PATH", "data/calc/analyzed_metrics.json"))
    return p.parse_args()


def main() -> int:
    args = parse_args()
    in_path = Path(args.input)
    if not in_path.exists():
        print(f"Input snapshot not found: {in_path}", file=sys.stderr)
        return 10

    try:
        snap = json.loads(in_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"Invalid snapshot JSON: {exc}", file=sys.stderr)
        return 10

    if not isinstance(snap, dict) or not isinstance(snap.get("prices"), dict):
        print("Snapshot missing prices dict", file=sys.stderr)
        return 10

    bm_block = snap.get("benchmark") if isinstance(snap.get("benchmark"), dict) else {}
    bm_rows = bm_block.get("rows") if isinstance(bm_block.get("rows"), list) else []
    bm_map = build_series_map(bm_rows)
    bench_dates = sorted(bm_map.keys())
    if not bench_dates:
        print("Benchmark 13060 has no valid aligned dates", file=sys.stderr)
        return 20

    as_of_date = bench_dates[-1]
    bench_closes = [bm_map[d]["close"] for d in bench_dates]

    prices_raw: dict[str, list[dict[str, Any]]] = snap["prices"]
    diagnostics_raw: dict[str, Any] = snap.get("diagnostics") if isinstance(snap.get("diagnostics"), dict) else {}
    missing_codes_raw = snap.get("missing_codes") if isinstance(snap.get("missing_codes"), list) else []

    stock_maps: dict[str, dict[str, dict[str, Any]]] = {}
    for raw_code, rows in prices_raw.items():
        code = normalize_code_5d(raw_code)
        if isinstance(rows, list):
            smap = build_series_map(rows)
            if smap:
                stock_maps[code] = smap

    sectors_cfg = load_sectors(Path(args.config))
    analyzed_sectors: list[dict[str, Any]] = []
    any_excluded = False

    for sec in sectors_cfg:
        used_codes: list[str] = []
        excluded_codes: list[str] = []
        active_maps: list[dict[str, dict[str, Any]]] = []

        for code in sec["codes"]:
            smap = stock_maps.get(code)
            overlap = sum(1 for d in bench_dates if d in smap) if smap else 0
            if smap and overlap >= 20:
                used_codes.append(code)
                active_maps.append(smap)
            else:
                excluded_codes.append(code)
                any_excluded = True

        if not active_maps:
            analyzed_sectors.append({
                "id": sec["id"],
                "name": sec["name"],
                "valid": False,
                "used_codes": used_codes,
                "excluded_codes": excluded_codes,
                "sell_climax": {"sell_climax": False, "qualified_days": 0},
            })
            continue

        # 13060 基準日インデックスへ等ウェイト合成（欠損日は直前有効値で前方補完）
        synth_closes: list[float] = []
        per_code_bases: dict[str, float] = {}
        for code, smap in zip(used_codes, active_maps):
            first_val = next((smap[d]["close"] for d in bench_dates if d in smap), None)
            if first_val and first_val > 0:
                per_code_bases[code] = first_val

        for dt in bench_dates:
            vals: list[float] = []
            for code, smap in zip(used_codes, active_maps):
                base = per_code_bases.get(code)
                if not base:
                    continue
                if dt in smap:
                    vals.append(smap[dt]["close"] / base)
                else:
                    prev_dt = max((d for d in bench_dates if d < dt and d in smap), default=None)
                    if prev_dt:
                        vals.append(smap[prev_dt]["close"] / base)
            synth_closes.append((sum(vals) / len(vals)) * 100.0 if vals else 100.0)

        rrg = calc_rrg(synth_closes, bench_closes, window=60)
        range_12w = calc_range_12w_pct(synth_closes)
        climax = calc_sell_climax(active_maps, bench_dates)

        analyzed_sectors.append({
            "id": sec["id"],
            "name": sec["name"],
            "valid": True,
            "used_codes": used_codes,
            "excluded_codes": excluded_codes,
            "aligned_obs_count": len(bench_dates),
            "last_close_index": round(synth_closes[-1], 2),
            "range_12w_pct": range_12w,
            "rrg": rrg,
            "sell_climax": climax,
            "triggers": sec["triggers"],
        })

    valid_sector_count = sum(1 for s in analyzed_sectors if s.get("valid"))
    if sectors_cfg and valid_sector_count == 0:
        print("No valid sectors after 13060 alignment", file=sys.stderr)
        return 20

    fallback_used = bool(snap.get("fallback_used", False))
    stale_days = snap.get("stale_days")
    if stale_days is not None:
        stale_days = int(to_finite_float(stale_days) or 0)

    out_payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "as_of_date": as_of_date,
        "benchmark": {
            "code": bm_block.get("code", "13060"),
            "mode": snap.get("benchmark_mode", "etf_13060_proxy"),
            "topix_index_available": bool(snap.get("topix_index_available", False)),
            "obs_count": len(bench_dates),
            "first_date": bench_dates[0],
            "last_date": bench_dates[-1],
        },
        "source_status": {
            "jquants_ok": bool(snap.get("jquants_ok", False)),
            "fallback_used": fallback_used,
            "stale_days": stale_days,
            "missing_codes_count": len(missing_codes_raw),
            "diagnostics_categories": sorted({
                str(v.get("category"))
                for v in diagnostics_raw.values()
                if isinstance(v, dict) and v.get("category")
            }),
        },
        "sectors": analyzed_sectors,
    }

    atomic_write_json(Path(args.out), out_payload)

    if fallback_used or any_excluded or missing_codes_raw:
        return 30
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
