"""Score analyzed sector metrics (100-pt) and export validated dashboard.json."""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.utils.io_schema import (  # noqa: E402
    ContractError,
    EXIT_CONFIG,
    EXIT_OK,
    atomic_write_json,
    load_and_validate_config,
    validate_dashboard_json,
)

JST = timezone(timedelta(hours=9))

RRG_POINTS = {
    "Improving": 35,
    "Leading": 25,
    "Lagging": 10,
    "Weakening": 0,
}

REQUIRED_DATA_STATUS_DEFAULTS: dict[str, Any] = {
    "jquants_ok": False,
    "mof_stale_days": 9999,
    "fred_stale_days": 9999,
    "yfinance_missing": [],
    "fallback_used": False,
}


def _to_finite_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _score_pbr(avg_pbr: float, thresholds: list[dict[str, Any]]) -> int:
    for item in thresholds:
        if avg_pbr < float(item["max"]):
            return int(item["points"])
    return 0


def _score_range_12w(pct: float, thresholds: list[dict[str, Any]]) -> int:
    for item in thresholds:
        if pct <= float(item["max"]):
            return int(item["points"])
    return 0


def _score_triggers(triggers: list[dict[str, Any]]) -> int:
    ma_score = 0.0
    regime_score = 0.0
    for t in triggers:
        if not t.get("available"):
            continue
        w = _to_finite_float(t.get("weight", 0.0), 0.0)
        if t.get("above_ma20"):
            ma_score += 15.0 * w
        if t.get("regime_ok"):
            regime_score += 15.0 * w
    return int(round(ma_score + regime_score))


def _score_external_cycle(calc_data: dict[str, Any]) -> int:
    delta = _to_finite_float(calc_data.get("order_inv_delta", 0.0), 0.0)
    if delta > 0.002:
        inv_pts = 8
    elif delta >= -0.002:
        inv_pts = 4
    else:
        inv_pts = 0

    macro_summary = calc_data.get("macro_summary", {})
    ratio_info = macro_summary.get("order_inv_ratio", {}) if isinstance(macro_summary, dict) else {}
    data_status = calc_data.get("data_status", {}) if isinstance(calc_data.get("data_status"), dict) else {}

    fred_stale = int(_to_finite_float(data_status.get("fred_stale_days", 9999), 9999))
    ratio_stale = bool(ratio_info.get("stale", fred_stale > 105))
    ratio_anomaly = bool(ratio_info.get("anomaly", False))

    if ratio_anomaly:
        inv_pts = 0
    elif ratio_stale and inv_pts > 4:
        inv_pts = 4

    tw_above = bool(calc_data.get("taiwan_above_ma20", False))
    asia_pts = 7 if tw_above else 0
    return int(min(15, max(0, inv_pts + asia_pts)))


def _derive_regime_tag(macro_bar: dict[str, Any]) -> str:
    jgb_above = bool(macro_bar.get("jgb_10y", {}).get("above_ma20", False))
    usd_above = bool(macro_bar.get("usdjpy", {}).get("above_ma20", False))
    tw_above = bool(macro_bar.get("taiwan_idx", {}).get("above_ma20", False))
    if jgb_above and tw_above:
        return "risk_on_rate_up"
    if (not usd_above) and (not tw_above):
        return "defensive_yen"
    if not tw_above:
        return "stress_shock"
    return "disinflation_carry"


def _normalize_data_status(raw_status: Any) -> dict[str, Any]:
    src = raw_status if isinstance(raw_status, dict) else {}
    out: dict[str, Any] = {
        "jquants_ok": bool(src.get("jquants_ok", REQUIRED_DATA_STATUS_DEFAULTS["jquants_ok"])),
        "mof_stale_days": int(_to_finite_float(src.get("mof_stale_days"), 9999)),
        "fred_stale_days": int(_to_finite_float(src.get("fred_stale_days"), 9999)),
        "yfinance_missing": (
            list(src["yfinance_missing"])
            if isinstance(src.get("yfinance_missing"), list)
            else []
        ),
        "fallback_used": bool(src.get("fallback_used", REQUIRED_DATA_STATUS_DEFAULTS["fallback_used"])),
    }
    for opt_key in (
        "estat_ok",
        "jq_fallback_used",
        "jq_stale_days",
        "jq_benchmark_code",
        "topix_index_available",
    ):
        if opt_key in src:
            out[opt_key] = src[opt_key]
    return out


def build_dashboard(config: dict[str, Any], calc_data: dict[str, Any]) -> dict[str, Any]:
    scoring_cfg = config["scoring"]
    pbr_th = scoring_cfg["pbr_thresholds"]
    rng_th = scoring_cfg["range_12w_thresholds"]
    macro_bar = calc_data["macro_summary"]
    regime_tag = _derive_regime_tag(macro_bar)
    ext_cycle_pts = _score_external_cycle(calc_data)
    data_status = _normalize_data_status(calc_data.get("data_status"))

    sector_cards: list[dict[str, Any]] = []
    for sec in calc_data["sectors"]:
        quad = sec["rrg"].get("quadrant", "Lagging")
        rrg_pts = int(RRG_POINTS.get(quad, 10))
        trig_pts = _score_triggers(sec.get("trigger_metrics", []))

        pbr_m = sec["pbr_metrics"]
        avg_pbr = _to_finite_float(pbr_m.get("avg_pbr"), 1.25)
        range_12w_pct = _to_finite_float(pbr_m.get("range_12w_pct"), 50.0)
        pbr_pts = _score_pbr(avg_pbr, pbr_th) + _score_range_12w(range_12w_pct, rng_th)
        val_pts = min(20, int(pbr_pts))

        breakdown = {
            "rrg_flow": rrg_pts,
            "trigger_macro": trig_pts,
            "valuation_pbr": val_pts,
            "external_cycle": ext_cycle_pts,
        }
        total_score = int(sum(breakdown.values()))

        climax = bool(sec.get("sell_climax_detail", {}).get("sell_climax", False))
        sector_cards.append(
            {
                "id": sec["id"],
                "name": sec["name"],
                "proxy_names": sec["proxy_names"],
                "total_score": total_score,
                "breakdown": breakdown,
                "flags": {
                    "sell_climax": climax,
                    "regime_tag": regime_tag,
                },
                "details": {
                    "avg_pbr": round(avg_pbr, 2),
                    "range_12w_pct": round(range_12w_pct, 1),
                    "rrg_ratio": _to_finite_float(sec["rrg"].get("rs_ratio"), 100.0),
                    "rrg_momentum": _to_finite_float(sec["rrg"].get("rs_momentum"), 100.0),
                    "rrg_quadrant": quad,
                    "trigger_label": sec["trigger_label"],
                },
            }
        )

    sector_cards.sort(key=lambda x: x["total_score"], reverse=True)

    return {
        "meta": {
            "system": "cyclical-jp",
            "as_of_date": calc_data["as_of_date"],
            "updated_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            "lookback_short_years": 5,
            "lookback_long_years": 15,
            "data_status": data_status,
        },
        "macro_bar": macro_bar,
        "sectors": sector_cards,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Score metrics and export dashboard.json.")
    parser.add_argument("--config", type=Path, default=ROOT / "config/jp_sectors.json")
    parser.add_argument("--calc", type=Path, default=ROOT / "data/calc/analyzed_metrics.json")
    parser.add_argument("--out", type=Path, default=ROOT / "data/dashboard.json")
    args = parser.parse_args()

    try:
        config = load_and_validate_config(args.config)
        calc_data = json.loads(args.calc.read_text(encoding="utf-8"))
        dashboard = build_dashboard(config, calc_data)
        max_bytes = int(config["scoring"].get("dashboard_max_bytes", 51200))
        validate_dashboard_json(dashboard, max_bytes=max_bytes)
        atomic_write_json(args.out, dashboard, allow_nan=False)
        print(f"[OK] wrote {args.out}")
        return EXIT_OK
    except ContractError as exc:
        print(f"[CONTRACT ERROR] {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except Exception as exc:
        print(f"[EXPORT ERROR] {exc}", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
