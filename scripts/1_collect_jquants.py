"""Collect short-window (<=90d) J-Quants free-tier snapshots as optional supplement."""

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
DEFAULT_BASE_URL = "https://api.jquants.com/v1"
FREE_TIER_MAX_DAYS = 90


def _now_jst_str() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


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
            return resp.json()
        except Exception as exc:
            last_err = exc
            if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
                break
            time.sleep(backoff)
    raise RuntimeError(f"J-Quants request failed: {last_err}")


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
            "tier": "free_12w_supplement",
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

    try:
        bench_raw = _request_json(f"{base_url}/indices/topix", headers=headers, params={"from": date_from, "to": date_to})
        bench_rows = bench_raw.get("topix") or bench_raw.get("daily_quotes") or []
        benchmark = [
            {
                "date": str(r.get("Date", ""))[:10],
                "close": float(r.get("Close", 0.0)),
                "turnover": float(r.get("TurnoverValue", 0.0) or 0.0),
            }
            for r in bench_rows
            if r.get("Date") and r.get("Close") is not None
        ]
        benchmark.sort(key=lambda x: x["date"])
    except Exception as exc:
        # Free tier / auth mismatch: degrade gracefully to yfinance primary
        return {
            "fetched_at": _now_jst_str(),
            "as_of_date": as_of_date,
            "ok": False,
            "tier": "free_12w_supplement",
            "error": str(exc),
            "missing_codes": [c for s in config["sectors"] for c in s["proxies"]],
            "benchmark": [],
            "prices": {},
            "fundamentals": {},
        }, EXIT_PARTIAL

    codes = [code for sec in config["sectors"] for code in sec["proxies"]]
    prices: dict[str, list[dict[str, Any]]] = {}
    fundamentals: dict[str, dict[str, Any]] = {}
    missing_codes: list[str] = []

    for code in codes:
        try:
            q_res = _request_json(
                f"{base_url}/prices/daily_quotes",
                headers=headers,
                params={"code": code, "from": date_from, "to": date_to},
            )
            quotes = q_res.get("daily_quotes", [])
            series = []
            for q in quotes:
                close_val = q.get("AdjustmentClose") if q.get("AdjustmentClose") is not None else q.get("Close")
                if not q.get("Date") or close_val is None:
                    continue
                open_val = q.get("AdjustmentOpen") if q.get("AdjustmentOpen") is not None else q.get("Open", close_val)
                high_val = q.get("AdjustmentHigh") if q.get("AdjustmentHigh") is not None else q.get("High", close_val)
                low_val = q.get("AdjustmentLow") if q.get("AdjustmentLow") is not None else q.get("Low", close_val)
                vol_val = q.get("AdjustmentVolume") if q.get("AdjustmentVolume") is not None else q.get("Volume", 0.0)
                turnover_val = q.get("TurnoverValue")
                if turnover_val is None:
                    turnover_val = float(close_val) * float(vol_val or 0.0)
                series.append(
                    {
                        "date": str(q["Date"])[:10],
                        "open": float(open_val),
                        "high": float(high_val),
                        "low": float(low_val),
                        "close": float(close_val),
                        "volume": float(vol_val or 0.0),
                        "turnover": float(turnover_val),
                    }
                )
            series.sort(key=lambda x: x["date"])
            if series:
                prices[code] = series
            else:
                missing_codes.append(code)
            time.sleep(sleep_sec)
        except Exception:
            missing_codes.append(code)

    snapshot = {
        "fetched_at": _now_jst_str(),
        "as_of_date": benchmark[-1]["date"] if benchmark else as_of_date,
        "ok": bool(prices),
        "tier": "free_12w_supplement",
        "missing_codes": missing_codes,
        "benchmark": benchmark,
        "prices": prices,
        "fundamentals": fundamentals,
    }
    return snapshot, (EXIT_OK if prices and not missing_codes else EXIT_PARTIAL)


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect J-Quants free-tier supplement.")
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
