"""Collect MOF JGB CSV, FRED inventory/orders, and yfinance macro + equities snapshots."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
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


def _fetch_mof_jgb(url: str, as_of_date: str, prev: dict[str, Any] | None) -> dict[str, Any]:
    try:
        resp = requests.get(url, timeout=30)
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

        reader = csv.reader(io.StringIO(text))
        series: list[dict[str, Any]] = []
        for row in reader:
            if not row or len(row) < 11:
                continue
            date_str = row[0].strip().replace("/", "-")
            if len(date_str) < 8 or not date_str[0].isdigit():
                continue
            try:
                y10 = float(row[10].strip())
            except ValueError:
                continue
            series.append({"date": date_str[:10], "value": y10})

        if not series:
            raise ValueError("MOF CSV parsed zero rows")
        series.sort(key=lambda x: x["date"])
        last_obs = series[-1]["date"]
        return {
            "ok": True,
            "last_obs_date": last_obs,
            "stale_days": _calc_stale_days(as_of_date, last_obs),
            "fallback_used": False,
            "series": series[-4500:],
        }
    except Exception as exc:
        if prev and prev.get("series"):
            last_obs = prev.get("last_obs_date")
            return {
                "ok": False,
                "error": str(exc),
                "last_obs_date": last_obs,
                "stale_days": _calc_stale_days(as_of_date, last_obs),
                "fallback_used": True,
                "series": prev["series"],
            }
        return {
            "ok": False,
            "error": str(exc),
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
    out = []
    for row in obs:
        val_str = row.get("value", ".")
        if val_str in (".", "", None):
            continue
        out.append({"date": str(row["date"])[:10], "value": float(val_str)})
    out.sort(key=lambda x: x["date"])
    return out


def _fetch_fred(
    fred_cfg: dict[str, str],
    as_of_date: str,
    lookback_years: int,
    prev: dict[str, Any] | None,
) -> dict[str, Any]:
    api_key = os.environ.get("FRED_API_KEY", "").strip()
    start_date = (datetime.now(JST) - timedelta(days=lookback_years * 366)).strftime("%Y-%m-%d")
    if not api_key:
        if prev and prev.get("series"):
            last_obs = prev.get("last_obs_date")
            return {
                "ok": False,
                "error": "FRED_API_KEY missing",
                "last_obs_date": last_obs,
                "stale_days": _calc_stale_days(as_of_date, last_obs),
                "fallback_used": True,
                "series": prev["series"],
            }
        return {
            "ok": False,
            "error": "FRED_API_KEY missing",
            "last_obs_date": None,
            "stale_days": 9999,
            "fallback_used": False,
            "series": {},
        }

    try:
        orders = _fetch_fred_series(fred_cfg["new_orders"], api_key, start_date)
        inv = _fetch_fred_series(fred_cfg["inventories"], api_key, start_date)
        inv_map = {r["date"]: r["value"] for r in inv if r["value"] != 0}
        ratio_series = [
            {"date": r["date"], "value": round(r["value"] / inv_map[r["date"]], 6)}
            for r in orders
            if r["date"] in inv_map
        ]
        last_obs = ratio_series[-1]["date"] if ratio_series else None
        return {
            "ok": bool(ratio_series),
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
            return {
                "ok": False,
                "error": str(exc),
                "last_obs_date": last_obs,
                "stale_days": _calc_stale_days(as_of_date, last_obs),
                "fallback_used": True,
                "series": prev["series"],
            }
        return {
            "ok": False,
            "error": str(exc),
            "last_obs_date": None,
            "stale_days": 9999,
            "fallback_used": False,
            "series": {},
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
                "last_obs_date": m_dates[-1],
                "stale_days": _calc_stale_days(as_of_date, m_dates[-1]),
                "fallback_used": False,
                "series": {"order_inv_ratio": ratio_series},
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
    parser = argparse.ArgumentParser(description="Collect MOF JGB, FRED, and yfinance snapshots.")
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
    yf_src = _fetch_yfinance(ext["yf_tickers"], args.as_of_date, args.lookback_years, prev_sources.get("yfinance"))
    eq_yf = _fetch_yf_equities(config, args.lookback_years, dry_run=False, as_of_date=args.as_of_date)

    payload = {
        "fetched_at": _now_jst_str(),
        "as_of_date": args.as_of_date,
        "sources": {
            "mof_jgb": mof_src,
            "fred": fred_src,
            "yfinance": yf_src,
        },
        "equities_yf": eq_yf,
    }

    if not (mof_src["ok"] or yf_src["ok"] or eq_yf["ok"]):
        print("[COLLECT ERROR] all macro and equity sources failed", file=sys.stderr)
        return EXIT_COLLECT

    atomic_write_json(args.out, payload, allow_nan=False)
    partial = (
        (not mof_src["ok"])
        or (not fred_src["ok"])
        or (not eq_yf["ok"])
        or bool(yf_src.get("missing"))
        or bool(eq_yf.get("missing"))
        or bool(mof_src.get("fallback_used") or fred_src.get("fallback_used") or yf_src.get("fallback_used"))
    )
    exit_code = EXIT_PARTIAL if partial else EXIT_OK
    print(f"[OK] wrote {args.out} (exit={exit_code})")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
