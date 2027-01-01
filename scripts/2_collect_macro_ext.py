# _fetch_yfinance の直後に追加する関数（2_collect_macro_ext.py 内に組み込み）
def _fetch_yf_equities(config: dict[str, Any], lookback_years: int, dry_run: bool, as_of_date: str) -> dict[str, Any]:
    if dry_run:
        base_date = datetime.strptime(as_of_date, "%Y-%m-%d")
        n = min(max(120, lookback_years * 250), 1800)
        dates = [(base_date - timedelta(days=int(i * 1.4))).strftime("%Y-%m-%d") for i in range(n)][::-1]
        bench = [{"date": d, "close": round(2700.0 + i * 0.4, 2), "turnover": 3_200_000_000_000.0} for i, d in enumerate(dates)]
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
                vol = float(vol_col.loc[idx]) if (vol_col is not None and idx in vol_col.index and vol_col.loc[idx] == vol_col.loc[idx]) else 0.0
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
                series_map[tk] = rows[-2500:]
            else:
                missing.append(tk)
        except Exception:
            missing.append(tk)

    bench = series_map.get(bench_tk, [])
    prices = {k: v for k, v in series_map.items() if k != bench_tk}
    return {"ok": bool(bench and prices), "missing": missing, "benchmark": bench, "prices": prices}
