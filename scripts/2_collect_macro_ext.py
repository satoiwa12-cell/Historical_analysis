"""Collect MOF JGB CSV, FRED inventory/orders, e-Stat IIP, and yfinance snapshots."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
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
DEFAULT_MOF_URLS = (
    "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
    "https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv",
)


def _now_jst_str() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _calc_stale_days(as_of_date: str, last_obs_date: str | None) -> int:
    if not last_obs_date:
        return 9999
    try:
        d_ref = datetime.strptime(as_of_date[:10], "%Y-%m-%d").date()
        d_obs = datetime.strptime(last_obs_date[:10], "%Y-%m-%d").date()
        return max(0, (d_ref - d_obs).days)
    except ValueError:
        return 9999


def _load_previous_sources(out_path: Path) -> dict[str, Any]:
    if not out_path.exists():
        return {}
    try:
        data = json.loads(out_path.read_text(encoding="utf-8"))
        return data.get("sources", {})
    except Exception:
        return {}


def _parse_mof_date(raw: str) -> str | None:
    s = raw.strip().strip('"')
    if not s:
        return None
    m = re.match(r"^([MTSHR令和平成昭和大正明治])(\d{1,2})\.(\d{1,2})\.(\d{1,2})$", s)
    if m:
        era, yr, mo, dy = m.group(1), int(m.group(2)), int(m.group(3)), int(m.group(4))
        base_map = {
            "M": 1867, "明治": 1867,
            "T": 1911, "大正": 1911,
            "S": 1925, "昭和": 1925,
            "H": 1988, "平成": 1988,
            "R": 2018, "令和": 2018,
        }
        base = base_map.get(era)
        if base is None:
            return None
        return f"{base + yr:04d}-{mo:02d}-{dy:02d}"

    norm = s.replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(norm[:19], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _find_10y_col_index(rows: list[list[str]]) -> int:
    for row in rows[:10]:
        cells = [c.strip().replace(" ", "") for c in row]
        for idx, cell in enumerate(cells):
            if cell in ("10Y", "10年", "10yr", "10-year"):
                return idx
    return 10


def _fetch_mof_jgb(url: str, as_of_date: str, prev: dict[str, Any] | None) -> dict[str, Any]:
    candidates = [url] + [u for u in DEFAULT_MOF_URLS if u != url]
    last_err: Exception | None = None

    for target_url in candidates:
        try:
            resp = requests.get(target_url, timeout=30)
            resp.raise_for_status()
            raw_bytes = resp.content
            text = None
            for enc in ("utf-8-sig", "cp932", "shift_jis", "latin-1"):
                try:
                    text = raw_bytes.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if text is None:
                raise ValueError("unable to decode MOF CSV")

            rows = list(csv.reader(io.StringIO(text)))
            y10_idx = _find_10y_col_index(rows)

            series: list[dict[str, Any]] = []
            for row in rows:
                if not row or len(row) <= y10_idx:
                    continue
                iso_date = _parse_mof_date(row[0])
                if not iso_date:
                    continue
                val_str = row[y10_idx].strip()
                if val_str in ("", "-", "—", "N/A", "NA", "nan", "NaN"):
                    continue
                try:
                    y10 = float(val_str)
                except ValueError:
                    continue
                series.append({"date": iso_date, "value": y10})

            if not series:
                raise ValueError(f"MOF CSV parsed zero rows (url={target_url}, y10_idx={y10_idx})")

            dedup: dict[str, float] = {}
            for item in series:
                dedup[item["date"]] = item["value"]
            merged = [{"date": d, "value": dedup[d]} for d in sorted(dedup.keys())]

            last_obs = merged[-1]["date"]
            return {
                "ok": True,
                "source_url": target_url,
                "last_obs_date": last_obs,
                "stale_days": _calc_stale_days(as_of_date, last_obs),
                "fallback_used": target_url != url,
                "series": merged[-4500:],
            }
        except Exception as exc:
            last_err = exc
            continue

    if prev and prev.get("series"):
        last_obs = prev.get("last_obs_date")
        return {
            "ok": False,
            "error": str(last_err),
            "last_obs_date": last_obs,
            "stale_days": _calc_stale_days(as_of_date, last_obs),
            "fallback_used": True,
            "series": prev["series"],
        }
    return {
        "ok": False,
        "error": str(last_err),
        "last_obs_date": None,
        "stale_days": 9999,
        "fallback_used": False,
        "series": [],
    }


def _fetch_fred_series(series_id: str, api_key: str, start_date: str) -> list[dict[str, Any]]:
    resp = requests.get(
        "https://api.stlouisfed.org/fred/series/observations",
        params={
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": start_date,
        },
        timeout=30,
    )
    resp.raise_for_status()
    obs = resp.json().get("observations", [])
    by_date: dict[str, float] = {}
    for row in obs:
        val_str = row.get("value", ".")
        if val_str in (".", "", None):
            continue
        try:
            val = float(val_str)
        except (TypeError, ValueError):
            continue
        if val <= 0.0:
            continue
        d_str = str(row.get("date", ""))[:10]
        if len(d_str) == 10:
            by_date[d_str] = val
    return [{"date": d, "value": by_date[d]} for d in sorted(by_date.keys())]


def _is_ratio_anomalous(ratio_series: list[dict[str, Any]]) -> bool:
    if not ratio_series:
        return True
    latest = float(ratio_series[-1]["value"])
    return latest < 0.55 or latest > 1.45


def _fetch_fred(
    fred_cfg: dict[str, str],
    as_of_date: str,
    lookback_years: int,
    prev: dict[str, Any] | None,
) -> dict[str, Any]:
    api_key = os.environ.get("FRED_API_KEY", "").strip()
    start_date = (datetime.now(JST) - timedelta(days=max(lookback_years, 5) * 366)).strftime("%Y-%m-%d")
    if not api_key:
        if prev and prev.get("series"):
            last_obs = prev.get("last_obs_date")
            prev_ratio = prev["series"].get("order_inv_ratio", []) if isinstance(prev["series"], dict) else []
            return {
                "ok": False,
                "error": "FRED_API_KEY missing",
                "last_obs_date": last_obs,
                "stale_days": _calc_stale_days(as_of_date, last_obs),
                "fallback_used": True,
                "ratio_anomaly": _is_ratio_anomalous(prev_ratio),
                "series": prev["series"],
            }
        return {
            "ok": False,
            "error": "FRED_API_KEY missing",
            "last_obs_date": None,
            "stale_days": 9999,
            "fallback_used": False,
            "ratio_anomaly": True,
            "series": {},
        }

    orders_id = fred_cfg["new_orders"]
    inv_id = fred_cfg["inventories"]
    try:
        orders = _fetch_fred_series(orders_id, api_key, start_date)
        inv = _fetch_fred_series(inv_id, api_key, start_date)
        orders_map = {r["date"]: r["value"] for r in orders}
        inv_map = {r["date"]: r["value"] for r in inv}
        common_dates = sorted(set(orders_map.keys()) & set(inv_map.keys()))
        ratio_series = [
            {"date": d, "value": round(orders_map[d] / inv_map[d], 6)}
            for d in common_dates
            if inv_map[d] > 0.0
        ]
        if len(ratio_series) < 3:
            raise ValueError(f"FRED aligned ratio observations too short ({len(ratio_series)})")
        anomaly = _is_ratio_anomalous(ratio_series)
        last_obs = ratio_series[-1]["date"]
        return {
            "ok": True,
            "ratio_anomaly": anomaly,
            "observations_count": len(ratio_series),
            "last_obs_date": last_obs,
            "stale_days": _calc_stale_days(as_of_date, last_obs),
            "fallback_used": False,
            "series": {
                "new_orders": orders[-400:],
                "inventories": inv[-400:],
                "order_inv_ratio": ratio_series[-400:],
            },
        }
    except Exception as exc:
        if prev and prev.get("series"):
            last_obs = prev.get("last_obs_date")
            prev_ratio = prev["series"].get("order_inv_ratio", []) if isinstance(prev["series"], dict) else []
            return {
                "ok": False,
                "error": str(exc),
                "ratio_anomaly": _is_ratio_anomalous(prev_ratio),
                "last_obs_date": last_obs,
                "stale_days": _calc_stale_days(as_of_date, last_obs),
                "fallback_used": True,
                "series": prev["series"],
            }
        return {
            "ok": False,
            "error": str(exc),
            "ratio_anomaly": True,
            "last_obs_date": None,
            "stale_days": 9999,
            "fallback_used": False,
            "series": {},
        }


def _parse_estat_time(raw: str) -> str | None:
    s = str(raw).strip()
    m = re.match(r"^(\d{4})(\d{2})(?:00)?$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-01"
    m_iso = re.match(r"^(\d{4})-(\d{2})(?:-\d{2})?$", s)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}-01"
    return None


def _build_estat_time_map(app_id: str, stats_data_id: str) -> dict[str, str]:
    resp = requests.get(
        "https://api.e-stat.go.jp/rest/3.0/app/json/getMetaInfo",
        params={"appId": app_id, "statsDataId": stats_data_id},
        timeout=30,
    )
    resp.raise_for_status()
    class_objs = (
        resp.json()
        .get("GET_META_INFO", {})
        .get("METADATA_INF", {})
        .get("CLASS_INF", {})
        .get("CLASS_OBJ", [])
    )
    if isinstance(class_objs, dict):
        class_objs = [class_objs]

    time_map: dict[str, str] = {}
    for obj in class_objs:
        if not isinstance(obj, dict) or str(obj.get("@id", "")).lower() != "time":
            continue
        classes = obj.get("CLASS", [])
        if isinstance(classes, dict):
            classes = [classes]
        for c in classes:
            if not isinstance(c, dict):
                continue
            code = str(c.get("@code", "")).strip()
            name = str(c.get("@name", "")).strip()
            m = re.match(r"^(\d{4})(\d{2})$", name)
            if code and m:
                time_map[code] = f"{m.group(1)}-{m.group(2)}-01"
    return time_map


def _fetch_estat_iip(as_of_date: str, prev: dict[str, Any] | None) -> dict[str, Any]:
    app_id = os.environ.get("ESTAT_APP_ID", "").strip()
    stats_data_id = os.environ.get("ESTAT_IIP_STATS_DATA_ID", "").strip()
    cd_cat01 = os.environ.get("ESTAT_IIP_CD_CAT01", "").strip() or "0001000"
    cd_tab = os.environ.get("ESTAT_IIP_CD_TAB", "").strip()

    has_prev = bool(prev and prev.get("series"))
    if not app_id or not stats_data_id:
        last_obs = prev.get("last_obs_date") if has_prev else None
        return {
            "ok": False,
            "skipped": True,
            "status_reason": "skipped",
            "reason": "ESTAT_APP_ID or ESTAT_IIP_STATS_DATA_ID not set",
            "last_obs_date": last_obs,
            "stale_days": _calc_stale_days(as_of_date, last_obs) if has_prev else 9999,
            "fallback_used": False,
            "cache_reused": has_prev,
            "series": prev["series"] if has_prev else [],
        }

    limit = 10000
    params: dict[str, Any] = {
        "appId": app_id,
        "statsDataId": stats_data_id,
        "cdCat01": cd_cat01,
        "limit": limit,
        "metaGetFlg": "N",
        "cntGetFlg": "N",
    }
    if cd_tab:
        params["cdTab"] = cd_tab

    try:
        time_map = _build_estat_time_map(app_id, stats_data_id)
        resp = requests.get(
            "https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData",
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        root_obj = resp.json().get("GET_STATS_DATA", {})
        result_obj = root_obj.get("RESULT", {})
        status_code = str(result_obj.get("STATUS", "0"))
        if status_code not in ("0", "1"):
            err_msg = str(result_obj.get("ERROR_MSG", "e-Stat API error"))
            raise RuntimeError(f"e-Stat STATUS={status_code}: {err_msg}")

        data_obj = root_obj.get("STATISTICAL_DATA", {}).get("DATA_INF", {})
        values = data_obj.get("VALUE", [])
        if isinstance(values, dict):
            values = [values]
        if not isinstance(values, list):
            values = []

        truncated = len(values) >= limit
        by_date: dict[str, float] = {}
        unmatched_time = 0
        for row in values:
            if not isinstance(row, dict):
                continue
            raw_time = str(row.get("@time", "")).strip()
            d_iso = time_map.get(raw_time) or _parse_estat_time(raw_time)
            if not d_iso:
                unmatched_time += 1
                continue
            try:
                val = float(row.get("$", ""))
            except (TypeError, ValueError):
                continue
            if val != val:
                continue
            by_date[d_iso] = val

        series = [{"date": d, "value": by_date[d]} for d in sorted(by_date.keys())]
        if not series:
            raise ValueError(f"e-Stat IIP returned zero valid monthly rows (unmatched_time={unmatched_time})")

        last_obs = series[-1]["date"]
        return {
            "ok": True,
            "skipped": False,
            "status_reason": "ok",
            "stats_data_id": stats_data_id,
            "cd_cat01": cd_cat01,
            "truncated": truncated,
            "unmatched_time_rows": unmatched_time,
            "last_obs_date": last_obs,
            "stale_days": _calc_stale_days(as_of_date, last_obs),
            "fallback_used": False,
            "cache_reused": False,
            "series": series[-240:],
        }
    except Exception as exc:
        last_obs = prev.get("last_obs_date") if has_prev else None
        reason = "network_error" if isinstance(exc, requests.RequestException) else "api_error"
        return {
            "ok": False,
            "skipped": False,
            "status_reason": "cache_fallback" if has_prev else reason,
            "error": str(exc),
            "last_obs_date": last_obs,
            "stale_days": _calc_stale_days(as_of_date, last_obs) if has_prev else 9999,
            "fallback_used": has_prev,
            "cache_reused": has_prev,
            "series": prev["series"] if has_prev else [],
        }


def _fetch_yfinance(
    tickers: dict[str, str],
    as_of_date: str,
    lookback_years: int,
    prev: dict[str, Any] | None,
) -> dict[str, Any]:
    try:
        import yfinance as yf  # type: ignore

        period = f"{max(1, lookback_years)}y"
        series_map: dict[str, list[dict[str, Any]]] = {}
        missing: list[str] = []
        latest_dates: list[str] = []

        for key, ticker in tickers.items():
            try:
                df = yf.download(ticker, period=period, interval="1d", progress=False, auto_adjust=True)
                if df is None or df.empty:
                    missing.append(key)
                    continue
                close_col = df["Close"]
                if hasattr(close_col, "columns"):
                    close_col = close_col.iloc[:, 0]
                rows = [
                    {"date": str(idx)[:10], "value": float(val)}
                    for idx, val in close_col.dropna().items()
                ]
                if not rows:
                    missing.append(key)
                    continue
                series_map[key] = rows[-4500:]
                latest_dates.append(rows[-1]["date"])
            except Exception:
                missing.append(key)

        prev_series = prev.get("series", {}) if prev else {}
        fallback_used = False
        for key in list(missing):
            if key in prev_series and prev_series[key]:
                series_map[key] = prev_series[key]
                fallback_used = True

        last_obs = max(latest_dates) if latest_dates else (prev.get("last_obs_date") if prev else None)
        return {
            "ok": len(series_map) > 0,
            "missing": missing,
            "last_obs_date": last_obs,
            "stale_days": _calc_stale_days(as_of_date, last_obs),
            "fallback_used": fallback_used,
            "series": series_map,
        }
    except Exception as exc:
        if prev and prev.get("series"):
            last_obs = prev.get("last_obs_date")
            return {
                "ok": False,
                "error": str(exc),
                "missing": list(tickers.keys()),
                "last_obs_date": last_obs,
                "stale_days": _calc_stale_days(as_of_date, last_obs),
                "fallback_used": True,
                "series": prev["series"],
            }
        return {
            "ok": False,
            "error": str(exc),
            "missing": list(tickers.keys()),
            "last_obs_date": None,
            "stale_days": 9999,
            "fallback_used": False,
            "series": {},
        }


def _fetch_yf_equities(
    config: dict[str, Any],
    lookback_years: int,
    dry_run: bool,
    as_of_date: str,
) -> dict[str, Any]:
    if dry_run:
        base_date = datetime.strptime(as_of_date, "%Y-%m-%d")
        n = min(max(120, lookback_years * 250), 1800)
        dates = [(base_date - timedelta(days=int(i * 1.4))).strftime("%Y-%m-%d") for i in range(n)][::-1]
        bench = [
            {"date": d, "close": round(2700.0 + i * 0.4, 2), "turnover": 3_200_000_000_000.0}
            for i, d in enumerate(dates)
        ]
        prices: dict[str, list[dict[str, Any]]] = {}
        for idx, sec in enumerate(config["sectors"]):
            for p_idx, tk in enumerate(sec.get("yf_proxies", [])):
                base = 1200.0 + idx * 700.0 + p_idx * 250.0
                prices[tk] = [
                    {
                        "date": d,
                        "open": round(base * (1.0 + 0.0005 * i) * 0.995, 2),
                        "high": round(base * (1.0 + 0.0005 * i) * 1.015, 2),
                        "low": round(base * (1.0 + 0.0005 * i) * 0.975, 2),
                        "close": round(base * (1.0 + 0.0005 * i), 2),
                        "volume": 1_200_000.0,
                        "turnover": round(base * (1.0 + 0.0005 * i) * 1_200_000.0, 0),
                    }
                    for i, d in enumerate(dates)
                ]
        return {"ok": True, "missing": [], "benchmark": bench, "prices": prices}

    import yfinance as yf  # type: ignore

    period = f"{max(1, lookback_years)}y"
    bench_tk = config["benchmark"].get("yf_proxy", "1306.T")
    tickers = [bench_tk] + [tk for sec in config["sectors"] for tk in sec.get("yf_proxies", [])]
    tickers = list(dict.fromkeys(tickers))

    missing: list[str] = []
    series_map: dict[str, list[dict[str, Any]]] = {}

    for tk in tickers:
        try:
            df = yf.download(tk, period=period, interval="1d", progress=False, auto_adjust=True)
            if df is None or df.empty:
                missing.append(tk)
                continue
            close_col = df["Close"]
            if hasattr(close_col, "columns"):
                close_col = close_col.iloc[:, 0]
            vol_col = df["Volume"] if "Volume" in df else None
            if vol_col is not None and hasattr(vol_col, "columns"):
                vol_col = vol_col.iloc[:, 0]
            rows = []
            for idx, val in close_col.dropna().items():
                d_str = str(idx)[:10]
                px = float(val)
                vol = (
                    float(vol_col.loc[idx])
                    if (vol_col is not None and idx in vol_col.index and vol_col.loc[idx] == vol_col.loc[idx])
                    else 0.0
                )
                rows.append(
                    {
                        "date": d_str,
                        "open": px,
                        "high": px,
                        "low": px,
                        "close": px,
                        "volume": vol,
                        "turnover": round(px * vol, 0),
                    }
                )
            if rows:
                series_map[tk] = rows[-4500:]
            else:
                missing.append(tk)
        except Exception:
            missing.append(tk)

    bench = series_map.get(bench_tk, [])
    prices = {k: v for k, v in series_map.items() if k != bench_tk}
    return {"ok": bool(bench and prices), "missing": missing, "benchmark": bench, "prices": prices}


def _build_dry_run_macro(config: dict[str, Any], as_of_date: str) -> dict[str, Any]:
    base_date = datetime.strptime(as_of_date, "%Y-%m-%d")
    dates = [(base_date - timedelta(days=int(i * 1.4))).strftime("%Y-%m-%d") for i in range(120)][::-1]

    mof_series = [{"date": d, "value": round(1.05 + 0.001 * i, 3)} for i, d in enumerate(dates)]
    yf_keys = list(config["external_sources"]["yf_tickers"].keys())
    yf_series = {
        k: [{"date": d, "value": round(100.0 + i * 0.25 + idx * 10, 2)} for i, d in enumerate(dates)]
        for idx, k in enumerate(yf_keys)
    }
    m_dates = [(base_date - timedelta(days=30 * i)).strftime("%Y-%m-%d") for i in range(24)][::-1]
    ratio_series = [{"date": d, "value": round(1.02 + 0.003 * i, 4)} for i, d in enumerate(m_dates)]
    iip_series = [{"date": d, "value": round(101.0 + 0.2 * i, 2)} for i, d in enumerate(m_dates)]

    return {
        "fetched_at": _now_jst_str(),
        "as_of_date": as_of_date,
        "source_mode": "dry_run",
        "sources": {
            "mof_jgb": {
                "ok": True,
                "last_obs_date": dates[-1],
                "stale_days": 0,
                "fallback_used": False,
                "series": mof_series,
            },
            "fred": {
                "ok": True,
                "ratio_anomaly": False,
                "last_obs_date": m_dates[-1],
                "stale_days": _calc_stale_days(as_of_date, m_dates[-1]),
                "fallback_used": False,
                "series": {"order_inv_ratio": ratio_series},
            },
            "meti_iip": {
                "ok": True,
                "skipped": False,
                "status_reason": "ok",
                "truncated": False,
                "last_obs_date": m_dates[-1],
                "stale_days": _calc_stale_days(as_of_date, m_dates[-1]),
                "fallback_used": False,
                "cache_reused": False,
                "series": iip_series,
            },
            "yfinance": {
                "ok": True,
                "missing": [],
                "last_obs_date": dates[-1],
                "stale_days": 0,
                "fallback_used": False,
                "series": yf_series,
            },
        },
        "equities_yf": _fetch_yf_equities(config, lookback_years=5, dry_run=True, as_of_date=as_of_date),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect MOF JGB, FRED, e-Stat IIP, and yfinance snapshots.")
    parser.add_argument("--config", type=Path, default=ROOT / "config/jp_sectors.json")
    parser.add_argument("--out", type=Path, default=ROOT / "data/raw/macro_snapshot.json")
    parser.add_argument("--as-of-date", type=str, default=datetime.now(JST).strftime("%Y-%m-%d"))
    parser.add_argument("--lookback-years", type=int, default=15)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    try:
        config = load_and_validate_config(args.config)
    except ContractError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return EXIT_CONFIG

    if args.dry_run:
        payload = _build_dry_run_macro(config, args.as_of_date)
        atomic_write_json(args.out, payload, allow_nan=False)
        print(f"[OK] wrote {args.out} (dry-run)")
        return EXIT_OK

    prev_sources = _load_previous_sources(args.out)
    ext = config["external_sources"]

    mof_src = _fetch_mof_jgb(ext["mof_jgb_csv"], args.as_of_date, prev_sources.get("mof_jgb"))
    fred_src = _fetch_fred(ext["fred_series"], args.as_of_date, args.lookback_years, prev_sources.get("fred"))
    estat_src = _fetch_estat_iip(args.as_of_date, prev_sources.get("meti_iip"))
    yf_src = _fetch_yfinance(ext["yf_tickers"], args.as_of_date, args.lookback_years, prev_sources.get("yfinance"))
    eq_yf = _fetch_yf_equities(config, args.lookback_years, dry_run=False, as_of_date=args.as_of_date)

    payload = {
        "fetched_at": _now_jst_str(),
        "as_of_date": args.as_of_date,
        "sources": {
            "mof_jgb": mof_src,
            "fred": fred_src,
            "meti_iip": estat_src,
            "yfinance": yf_src,
        },
        "equities_yf": eq_yf,
    }

    if not (mof_src["ok"] or yf_src["ok"] or eq_yf["ok"]):
        print("[COLLECT ERROR] all macro and equity sources failed", file=sys.stderr)
        return EXIT_COLLECT

    atomic_write_json(args.out, payload, allow_nan=False)
    estat_failed = (not estat_src.get("skipped", False)) and (not estat_src.get("ok", False))
    real_fallback = bool(
        mof_src.get("fallback_used")
        or fred_src.get("fallback_used")
        or estat_src.get("fallback_used")
        or yf_src.get("fallback_used")
    )
    partial = (
        (not mof_src["ok"])
        or (not fred_src["ok"])
        or estat_failed
        or (not eq_yf["ok"])
        or bool(yf_src.get("missing"))
        or bool(eq_yf.get("missing"))
        or real_fallback
    )
    exit_code = EXIT_PARTIAL if partial else EXIT_OK
    print(f"[OK] wrote {args.out} (exit={exit_code})")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
