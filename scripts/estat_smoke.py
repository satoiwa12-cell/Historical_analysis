import json
import os
import re
import requests

app_id = os.environ.get("ESTAT_APP_ID", "").strip()
stats_id = os.environ.get("ESTAT_IIP_STATS_DATA_ID", "").strip()
cd_cat01 = os.environ.get("ESTAT_IIP_CD_CAT01", "").strip()
cd_tab = os.environ.get("ESTAT_IIP_CD_TAB", "").strip()

print(json.dumps({
    "has_app_id": bool(app_id),
    "has_stats_data_id": bool(stats_id),
    "cd_cat01": cd_cat01 or None,
    "cd_tab": cd_tab or None,
}, ensure_ascii=False))

if not app_id or not stats_id:
    raise SystemExit(0)

params = {
    "appId": app_id,
    "statsDataId": stats_id,
    "limit": 10000,
    "metaGetFlg": "N",
    "cntGetFlg": "N",
}
if cd_cat01:
    params["cdCat01"] = cd_cat01
if cd_tab:
    params["cdTab"] = cd_tab

resp = requests.get("https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData", params=params, timeout=30)
resp.raise_for_status()
root = resp.json().get("GET_STATS_DATA", {})
result = root.get("RESULT", {})
values = root.get("STATISTICAL_DATA", {}).get("DATA_INF", {}).get("VALUE", [])
if isinstance(values, dict):
    values = [values]

times = sorted({str(r.get("@time", "")) for r in values if isinstance(r, dict) and r.get("@time")})
bad_time = sum(1 for r in values if isinstance(r, dict) and not re.match(r"^(\d{4})(\d{2})(?:00)?$", str(r.get("@time", "")).strip()))

print(json.dumps({
    "status": result.get("STATUS"),
    "error_msg": result.get("ERROR_MSG"),
    "value_rows": len(values),
    "unique_times": len(times),
    "min_time": times[0] if times else None,
    "max_time": times[-1] if times else None,
    "unmatched_time_rows": bad_time,
}, ensure_ascii=False))

