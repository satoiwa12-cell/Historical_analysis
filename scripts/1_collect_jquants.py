import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import requests

BASE_URL = "https://api.jquants.com"
BENCHMARK_ETF_CODE = "13060"
FREE_LAG_DAYS = 84  # Freeプランの12週間遅延ガード


@dataclass
class FetchResult:
    code: str
    ok: bool
    status: int
    rows: list[dict[str, Any]]
    category: str  # ok | empty | http_error | rate_limited | network_error | invalid_payload
    detail: str = ""
    attempts: int = 1


def normalize_code_5d(code: Any) -> str:
    raw = str(code).strip()
    if raw.endswith(".T"):
        raw = raw[:-2]
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 4:
        return f"{digits}0"
    return digits


def parse_iso_date(value: Any) -> date | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def extract_rows(payload: Any) -> list[dict[str, Any]] | None:
    if not isinstance(payload, dict):
        return None
    for key in ("data", "daily_quotes", "bars"):
        val = payload.get(key)
        if isinstance(val, list):
            return [r for r in val if isinstance(r, dict)]
    return None


def compute_backoff_seconds(resp: requests.Response, attempt: int, base_wait: float) -> float:
    retry_after = resp.headers.get("Retry-After", "").strip()
    if retry_after.isdigit():
        return max(float(retry_after), base_wait)
    return min(120.0, base_wait * (2 ** attempt))


def fetch_bars_daily(
    session: requests.Session,
    code: str,
    date_from: str,
    date_to: str,
    max_retries: int = 3,
    base_backoff: float = 15.0,
) -> FetchResult:
    url = f"{BASE_URL}/v2/equities/bars/daily"
    params = {"code": code, "from": date_from, "to": date_to}
    last_status = 0
    last_detail = ""
    last_cat = "network_error"

    for attempt in range(1, max_retries + 1):
        try:
            resp = session.get(url, params=params, timeout=25)
        except requests.RequestException as exc:
            last_detail = f"{type(exc).__name__}: {exc}"
            last_cat = "network_error"
            if attempt < max_retries:
                time.sleep(min(60.0, base_backoff * attempt))
                continue
            return FetchResult(code, False, 0, [], last_cat, last_detail, attempt)

        last_status = resp.status_code
        if resp.status_code == 429:
            last_cat = "rate_limited"
            last_detail = resp.text[:180].replace("\n", " ")
            if attempt < max_retries:
                time.sleep(compute_backoff_seconds(resp, attempt, base_backoff))
                continue
            return FetchResult(code, False, 429, [], last_cat, last_detail, attempt)

        if resp.status_code != 200:
            last_cat = "http_error"
            last_detail = resp.text[:180].replace("\n", " ")
            return FetchResult(code, False, resp.status_code, [], last_cat, last_detail, attempt)

        try:
            payload = resp.json()
        except ValueError:
            return FetchResult(code, False, 200, [], "invalid_payload", "invalid_json", attempt)

        rows = extract_rows(payload)
        if rows is None:
            return FetchResult(code, False, 200, [], "invalid_payload", "missing_rows_list", attempt)
        if not rows:
            return FetchResult(code, False, 200, [], "empty", "zero_rows_in_window", attempt)
        return FetchResult(code, True, 200, rows, "ok", "", attempt)

    return FetchResult(code, False, last_status, [], last_cat, last_detail, max_retries)


def load_target_codes(config_path: Path) -> list[str]:
    if not config_path.exists():
        return []
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    raw_sectors = cfg.get("sectors", {})
    sector_items = raw_sectors.values() if isinstance(raw_sectors, dict) else raw_sectors

    codes: list[str] = []
    for sec in sector_items:
        if not isinstance(sec, dict):
            continue
        loaded_from_sec = False
        for key in ("proxies", "codes", "tickers", "proxy_codes"):
            vals = sec.get(key)
            if isinstance(vals, list) and vals:
                for raw in vals:
                    norm = normalize_code_5d(raw)
                    if norm and norm not in codes:
                        codes.append(norm)
                loaded_from_sec = True
                break
        if not loaded_from_sec and isinstance(sec.get("yf_proxies"), list):
            for raw in sec["yf_proxies"]:
                norm = normalize_code_5d(raw)
                if norm and norm not in codes:
                    codes.append(norm)
    return codes


def max_row_date(rows: list[dict[str, Any]]) -> str | None:
    dates: list[str] = []
    for row in rows:
        for k in ("Date", "date"):
            d = parse_iso_date(row.get(k))
            if d:
                dates.append(d.isoformat())
                break
    return max(dates) if dates else None


def load_previous_snapshot(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Collect J-Quants V2 snapshot (Free-plan safe)")
    p.add_argument("--config", default=os.environ.get("JP_SECTORS_CONFIG", "config/jp_sectors.json"))
    p.add_argument("--out", default=os.environ.get("JQUANTS_OUT_PATH", "data/raw/jquants_snapshot.json"))
    p.add_argument("--lookback-days", type=int, default=int(os.environ.get("JQUANTS_LOOKBACK_DAYS", "120")))
    p.add_argument("--sleep-sec", type=float, default=float(os.environ.get("JQUANTS_SLEEP_SEC", "12.5")))
    p.add_argument("--codes", default="", help="Comma-separated override codes (4 or 5 digits)")
    p.add_argument("--dry-run", action="store_true", help="Validate config/window without API calls")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    api_key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        print("JQUANTS_API_KEY is missing", file=sys.stderr)
        return 10

    today_utc = datetime.now(timezone.utc).date()
    max_allowed_to = today_utc - timedelta(days=FREE_LAG_DAYS)
    date_to = max_allowed_to.isoformat()
    date_from = (max_allowed_to - timedelta(days=max(1, args.lookback_days))).isoformat()

    if args.codes.strip():
        codes = [normalize_code_5d(c) for c in args.codes.split(",") if normalize_code_5d(c)]
    else:
        codes = load_target_codes(Path(args.config))

    if not codes:
        print("No target codes loaded", file=sys.stderr)
        return 10

    out_path = Path(args.out)
    prev_snapshot = load_previous_snapshot(out_path)

    if args.dry_run:
        print(json.dumps({"dry_run": True, "window": {"from": date_from, "to": date_to}, "codes": codes}, ensure_ascii=False))
        return 0

    session = requests.Session()
    session.headers.update({"x-api-key": api_key})

    bm_res = fetch_bars_daily(session, BENCHMARK_ETF_CODE, date_from, date_to)
    time.sleep(max(0.0, args.sleep_sec))

    prices: dict[str, list[dict[str, Any]]] = {}
    missing_codes: list[str] = []
    diagnostics: dict[str, dict[str, Any]] = {}
    error_counts: dict[str, int] = {}

    for code in codes:
        res = fetch_bars_daily(session, code, date_from, date_to)
        last_dt = max_row_date(res.rows) if res.rows else None
        diagnostics[code] = {
            "ok": res.ok,
            "status": res.status,
            "category": res.category,
            "row_count": len(res.rows),
            "last_date": last_dt,
            "attempts": res.attempts,
            "detail": res.detail,
        }
        if res.ok:
            prices[code] = res.rows
        else:
            missing_codes.append(code)
            error_counts[res.category] = error_counts.get(res.category, 0) + 1
        time.sleep(max(0.0, args.sleep_sec))

    core_ok = bm_res.ok and len(prices) > 0
    fallback_used = False
    stale_days: int | None = None

    benchmark_block = {
        "code": BENCHMARK_ETF_CODE,
        "ok": bm_res.ok,
        "status": bm_res.status,
        "category": bm_res.category,
        "last_date": max_row_date(bm_res.rows) if bm_res.rows else None,
        "rows": bm_res.rows,
    }

    if not core_ok and prev_snapshot and isinstance(prev_snapshot.get("prices"), dict) and prev_snapshot["prices"]:
        prices = prev_snapshot["prices"]
        prev_bm = prev_snapshot.get("benchmark") if isinstance(prev_snapshot.get("benchmark"), dict) else {}
        benchmark_block["rows"] = prev_bm.get("rows", [])
        benchmark_block["fallback_from_fetched_at"] = prev_snapshot.get("fetched_at_utc")
        fallback_used = True
        prev_dt = parse_iso_date(prev_bm.get("last_date")) or parse_iso_date(str(prev_snapshot.get("fetched_at_utc", "")))
        if prev_dt:
            stale_days = max(0, (today_utc - prev_dt).days)

    snapshot = {
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "window": {"from": date_from, "to": date_to, "free_lag_days": FREE_LAG_DAYS},
        "jquants_ok": bool(core_ok),
        "topix_index_available": False,
        "benchmark_mode": "etf_13060_proxy",
        "fallback_used": fallback_used,
        "stale_days": stale_days,
        "summary": {
            "requested_codes": len(codes),
            "fetched_ok_codes": len(prices),
            "missing_count": len(missing_codes),
            "error_counts": error_counts,
        },
        "benchmark": benchmark_block,
        "prices": prices,
        "missing_codes": missing_codes,
        "diagnostics": diagnostics,
    }

    atomic_write_json(out_path, snapshot)

    if not core_ok and not fallback_used:
        return 20
    if missing_codes or fallback_used or not bm_res.ok:
        return 30
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
