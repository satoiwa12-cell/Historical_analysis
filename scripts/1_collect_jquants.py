"""Collect TOPIX and 21 proxy equity prices/fundamentals from J-Quants API."""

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
    EXIT_COLLECT,
    EXIT_CONFIG,
    EXIT_OK,
    EXIT_PARTIAL,
    atomic_write_json,
    load_and_validate_config,
)

JST = timezone(timedelta(hours=9))
DEFAULT_BASE_URL = "https://api.jquants.com/v1"


def _now_jst_str() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _today_jst_date() -> datetime:
    return datetime.now(JST)


def _request_json(url: str, headers: dict[str, str], params: dict[str, Any], retries: int = 3) -> dict[str, Any]:
    backoff = 2.0
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=30)
            if resp.status_code == 429:
                time.sleep(backoff * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # pragma: no cover
            last_err = exc
            time.sleep(backoff)
    raise RuntimeError(f"J-Quants request failed: {last_err}")


def _resolve_id_token(base_url: str, refresh_token: str) -> str:
    resp = requests.post(
        f"{base_url}/token/auth_refresh",
        params={"refreshtoken": refresh_token},
        timeout=30,
    )
    resp.raise_for_status()
    token = resp.json().get("idToken")
    if not token:
        raise RuntimeError("failed to acquire J-Quants idToken")
    return str(token)


def _build_dry_run_snapshot(config: dict[str, Any], lookback_years: int) -> dict[str, Any]:
    today = _today_jst_date()
    days = lookback_years * 250
    dates = [(today - timedelta(days=int(i * 1.4))).strftime("%Y-%m-%d") for i in range(days)][::-1]

    bench_series = [
        {"date": d, "close": round(2700.0 + (i % 120) * 1.8, 2), "turnover": 3_500_000_000_000.0}
        for i, d in enumerate(dates)
    ]
    prices: dict[str, list[dict[str, Any]]] = {}
    fundamentals: dict[str, dict[str, Any]] = {}

    for idx, sec in enumerate(config["sectors"]):
        for p_idx, code in enumerate(sec["proxies"]):
            base_px = 1500.0 + idx * 900.0 + p_idx * 350.0
            series = []
            for i, d in enumerate(dates):
                px = round(base_px * (1.0 + 0.0004 * (i - days // 2) + 0.015 * ((i + p_idx) % 7 - 3)), 2)
                open_px = round(px * 0.996, 2)
                high_px = round(px * 1.015, 2)
                low_px = round(px * 0.975, 2)
                vol = 2_000_000.0 * (1.8 if (i >= len(dates) - 2 and p_idx == 0) else 1.0)
                prices[code] = series
                series.append(
                    {
                        "date": d,
                        "open": open_px,
                        "high": high_px,
                        "low": low_px,
                        "close": px,
                        "volume": vol,
                        "turnover": round(px * vol, 0),
                    }
                )
            fundamentals[code] = {
                "disclosed_date": dates[-20],
                "bps": round(base_px / 1.15, 2),
                "div_forecast": round(base_px * 0.03, 2),
            }

    return {
        "fetched_at": _now_jst_str(),
        "as_of_date": dates[-1],
        "source_mode": "dry_run",
        "benchmark": bench_series,
        "prices": prices,
        "fundamentals": fundamentals,
    }


def collect_jquants(config: dict[str, Any], lookback_years: int, sleep_sec: float, dry_run: bool) -> tuple[dict[str, Any], int]:
    if dry_run:
        return _build_dry_run_snapshot(config, lookback_years), EXIT_OK

    api_key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("JQUANTS_API_KEY is not set")

    base_url = os.environ.get("JQUANTS_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    # Support both direct bearer key and refresh token exchange
    if api_key.count(".") == 2 and len(api_key) > 300:
        headers = {"Authorization": f"Bearer {api_key}"}
    else:
        try:
            id_token = _resolve_id_token(base_url, api_key)
            headers = {"Authorization": f"Bearer {id_token}"}
        except Exception:
            headers = {"x-api-key": api_key}

    date_from = (_today_jst_date() - timedelta(days=lookback_years * 366)).strftime("%Y%m%d")
    date_to = _today_jst_date().strftime("%Y%m%d")

    bench_code = config["benchmark"]["code"]
    bench_raw = _request_json(
        f"{base_url}/indices/topix",
        headers=headers,
        params={"from": date_from, "to": date_to},
    )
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
    if not benchmark:
        raise RuntimeError("benchmark TOPIX data is empty")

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
            if not series:
                missing_codes.append(code)
            else:
                prices[code] = series

            time.sleep(sleep_sec)

            f_res = _request_json(
                f"{base_url}/fins/statements",
                headers=headers,
                params={"code": code},
            )
            stmts = f_res.get("statements", [])
            if stmts:
                stmts.sort(key=lambda x: str(x.get("DisclosedDate", "")))
                latest = stmts[-1]
                bps_raw = latest.get("BookValuePerShare")
                div_raw = latest.get("ForecastDividendPerShareAnnual")
                fundamentals[code] = {
                    "disclosed_date": str(latest.get("DisclosedDate", ""))[:10],
                    "bps": float(bps_raw) if bps_raw not in (None, "") else 0.0,
                    "div_forecast": float(div_raw) if div_raw not in (None, "") else 0.0,
                }
            time.sleep(sleep_sec)
        except Exception:
            missing_codes.append(code)

    if not prices:
        raise RuntimeError("all proxy equity quotes failed")

    snapshot = {
        "fetched_at": _now_jst_str(),
        "as_of_date": benchmark[-1]["date"],
        "benchmark_code": bench_code,
        "missing_codes": missing_codes,
        "benchmark": benchmark,
        "prices": prices,
        "fundamentals": fundamentals,
    }
    exit_code = EXIT_PARTIAL if missing_codes else EXIT_OK
    return snapshot, exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect J-Quants quotes and fundamentals.")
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

    try:
        snapshot, exit_code = collect_jquants(
            config=config,
            lookback_years=args.lookback_years,
            sleep_sec=args.sleep_sec,
            dry_run=args.dry_run,
        )
        atomic_write_json(args.out, snapshot, allow_nan=False)
        print(f"[OK] wrote {args.out} (exit={exit_code})")
        return exit_code
    except Exception as exc:
        print(f"[COLLECT ERROR] {exc}", file=sys.stderr)
        return EXIT_COLLECT


if __name__ == "__main__":
    raise SystemExit(main())

