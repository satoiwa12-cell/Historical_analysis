"""Collect short-window (<=90d) J-Quants v2 free-tier snapshots as optional supplement."""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.utils.io_schema import (  # noqa: E402
    ContractError,
    EXIT_CONFIG,
    EXIT_OK,
    EXIT_PARTIAL,
    atomic_write_json,
    load_and_validate_config,
)

JST = timezone(timedelta(hours=9))
DEFAULT_BASE_URL = "https://api.jquants.com/v2"
FREE_TIER_MAX_DAYS = 90
MAX_PAGES = 50


def _now_jst_str() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _pick_first(row: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return default


def _to_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        out = float(val)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def _request_json(url: str, headers: dict[str, str], params: dict[str, Any], retries: int = 2) -> dict[str, Any]:
    backoff = 2.0
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=25)
            if resp.status_code == 429:
                time.sleep(backoff * (attempt + 1))
                continue
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise RuntimeError("J-Quants response is not a JSON object")
            return payload
        except Exception as exc:
            last_err = exc
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code in (400, 401, 403, 404):
                break
            time.sleep(backoff)
    raise RuntimeError(f"J-Quants request failed: {last_err}")


def _request_paginated_rows(
    base_url: str,
    paths_and_params: list[tuple[str, dict[str, Any]]],
    headers: dict[str, str],
    row_keys: tuple[str, ...],
    sleep_sec: float,
) -> list[dict[str, Any]]:
    last_err: Exception | None = None
    for path, base_params in paths_and_params:
        url = f"{base_url}{path}"
        rows: list[dict[str, Any]] = []
        pagination_key: str | None = None
        try:
            for _ in range(MAX_PAGES):
                params = dict(base_params)
                if pagination_key:
                    params["pagination_key"] = pagination_key
                payload = _request_json(url, headers=headers, params=params)

                page_rows: list[dict[str, Any]] = []
                for key in row_keys:
                    candidate = payload.get(key)
                    if isinstance(candidate, list):
                        page_rows = [r for r in candidate if isinstance(r, dict)]
                        break
                rows.extend(page_rows)

                next_key = payload.get("pagination_key") or payload.get("next_page_token")
                if not next_key or str(next_key) == pagination_key:
                    break
                pagination_key = str(next_key)
                if sleep_sec > 0:
                    time.sleep(min(sleep_sec, 1.0))
            return rows
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(str(last_err) if last_err else "no J-Quants rows retrieved")


def _build_dry_run_snapshot(config: dict[str, Any]) -> dict[str, Any]:
    today = datetime.now(JST)
    dates = [(today - timedelta(days=int(i * 1.4))).strftime("%Y-%m-%d") for i in range(65)][::-1]
    bench = [{"date": d, "close": round(2750.0 + i * 1.2, 2), "turnover": 3_400_000_000_000.0} for i, d in enumerate(dates)]
    prices: dict[str, list[dict[str, Any]]] = {}
    fundamentals: dict[str, dict[str, Any]] = {}
    for idx, sec in enumerate(config["sectors"]):
        for p_idx, code in enumerate(sec["proxies"]):
            base = 1500.0 + idx * 800.0 + p_idx * 300.0
            prices[code] = [
                {
                    "date": d,
                    "open": round(base * 0.995, 2),
                    "high": round(base * 1.015, 2),
                    "low": round(base * 0.975, 2),
                    "close": round(base * (1.0 + 0.002 * i), 2),
                    "volume": 1_500_000.0,
                    "turnover": round(base * 1_500_000.0, 0),
                }
                for i, d in enumerate(dates)
            ]
            fundamentals[code] = {"disclosed_date": dates[-10], "bps": round(base / 1.15, 2), "div_forecast": 0.0}
    return {
        "fetched_at": _now_jst_str(),
        "as_of_date": dates[-1],
        "ok": True,
        "tier": "dry_run",
        "missing_codes": [],
        "benchmark": bench,
        "prices": prices,
        "fundamentals": fundamentals,
    }


def _normalize_jq_code(code: str) -> str:
    cleaned = code.strip()
    if len(cleaned) == 4 and cleaned.isdigit():
        return f"{cleaned}0"
    return cleaned


def collect_jquants(config: dict[str, Any], lookback_years: int, sleep_sec: float, dry_run: bool) -> tuple[dict[str, Any], int]:
    now_jst = datetime.now(JST)
    as_of_date = now_jst.strftime("%Y-%m-%d")

    if dry_run:
        return _build_dry_run_snapshot(config), EXIT_OK

    api_key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not api_key:
        return {
            "fetched_at": _now_jst_str(),
            "as_of_date": as_of_date,
            "ok": False,
            "tier": "v2_free_12w_supplement",
            "error": "JQUANTS_API_KEY not set",
            "missing_codes": [],
            "benchmark": [],
            "prices": {},
            "fundamentals": {},
        }, EXIT_PARTIAL

    base_url = os.environ.get("JQUANTS_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    headers = {"x-api-key": api_key}
    days = min(max(30, lookback_years * 365), FREE_TIER_MAX_DAYS)
    date_from = (now_jst - timedelta(days=days)).strftime("%Y%m%d")
    date_to = now_jst.strftime("%Y%m%d")

    benchmark: list[dict[str, Any]] = []
    bench_error: str | None = None
    try:
        bench_rows = _request_paginated_rows(
            base_url=base_url,
            paths_and_params=[
                ("/indices/bars/daily/topix", {"from": date_from, "to": date_to}),
                ("/indices/bars/daily", {"code": "0000", "from": date_from, "to": date_to}),
                ("/indices/topix", {"from": date_from, "to": date_to}),
            ],
            headers=headers,
            row_keys=("data", "info", "topix", "indices", "daily_quotes"),
            sleep_sec=sleep_sec,
        )
        dedup_bench: dict[str, dict[str, Any]] = {}
        for r in bench_rows:
            d_str = str(_pick_first(r, ("Date", "date"), ""))[:10]
            close_val = _to_float(_pick_first(r, ("C", "Close", "c", "close")))
            if not d_str or close_val is None:
                continue
            turnover_val = _to_float(_pick_first(r, ("Va", "TurnoverValue", "va", "turnover")), 0.0) or 0.0
            dedup_bench[d_str] = {"date": d_str, "close": close_val, "turnover": turnover_val}
        benchmark = [dedup_bench[k] for k in sorted(dedup_bench.keys())]
    except Exception as exc:
        bench_error = str(exc)

    codes = list(dict.fromkeys(code for sec in config["sectors"] for code in sec["proxies"]))
    prices: dict[str, list[dict[str, Any]]] = {}
    fundamentals: dict[str, dict[str, Any]] = {}
    missing_codes: list[str] = []

    for code in codes:
        query_code = _normalize_jq_code(code)
        try:
            quotes = _request_paginated_rows(
                base_url=base_url,
                paths_and_params=[
                    ("/equities/bars/daily", {"code": query_code, "from": date_from, "to": date_to}),
                    ("/prices/daily_quotes", {"code": query_code, "from": date_from, "to": date_to}),
                ],
                headers=headers,
                row_keys=("data", "info", "daily_quotes"),
                sleep_sec=sleep_sec,
            )
            dedup_series: dict[str, dict[str, Any]] = {}
            for q in quotes:
                d_str = str(_pick_first(q, ("Date", "date"), ""))[:10]
                close_val = _to_float(_pick_first(q, ("AdjC", "AdjustmentClose", "C", "Close", "close")))
                if not d_str or close_val is None:
                    continue
                open_val = _to_float(_pick_first(q, ("AdjO", "AdjustmentOpen", "O", "Open", "open")), close_val) or close_val
                high_val = _to_float(_pick_first(q, ("AdjH", "AdjustmentHigh", "H", "High", "high")), close_val) or close_val
                low_val = _to_float(_pick_first(q, ("AdjL", "AdjustmentLow", "L", "Low", "low")), close_val) or close_val
                vol_val = _to_float(_pick_first(q, ("AdjVo", "AdjustmentVolume", "Vo", "Volume", "volume")), 0.0) or 0.0
                turnover_val = _to_float(_pick_first(q, ("Va", "TurnoverValue", "turnover")))
                if turnover_val is None:
                    turnover_val = close_val * vol_val
                dedup_series[d_str] = {
                    "date": d_str,
                    "open": open_val,
                    "high": high_val,
                    "low": low_val,
                    "close": close_val,
                    "volume": vol_val,
                    "turnover": turnover_val,
                }
            series = [dedup_series[k] for k in sorted(dedup_series.keys())]
            if series:
                prices[code] = series
            else:
                missing_codes.append(code)
            if sleep_sec > 0:
                time.sleep(sleep_sec)
        except Exception:
            missing_codes.append(code)

    ok = bool(prices or benchmark)
    snapshot: dict[str, Any] = {
        "fetched_at": _now_jst_str(),
        "as_of_date": benchmark[-1]["date"] if benchmark else as_of_date,
        "ok": ok,
        "tier": "v2_free_12w_supplement",
        "missing_codes": missing_codes,
        "benchmark": benchmark,
        "prices": prices,
        "fundamentals": fundamentals,
    }
    if not ok and bench_error:
        snapshot["error"] = bench_error

    exit_code = EXIT_OK if (prices and benchmark and not missing_codes) else EXIT_PARTIAL
    return snapshot, exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect J-Quants v2 free-tier supplement.")
    parser.add_argument("--config", type=Path, default=ROOT / "config/jp_sectors.json")
    parser.add_argument("--out", type=Path, default=ROOT / "data/raw/jquants_snapshot.json")
    parser.add_argument("--lookback-years", type=int, default=5)
    parser.add_argument("--sleep-sec", type=float, default=1.5)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    try:
        config = load_and_validate_config(args.config)
    except ContractError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return EXIT_CONFIG

    snapshot, exit_code = collect_jquants(config, args.lookback_years, args.sleep_sec, args.dry_run)
    atomic_write_json(args.out, snapshot, allow_nan=False)
    print(f"[OK] wrote {args.out} (ok={snapshot.get('ok')}, exit={exit_code})")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
