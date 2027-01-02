import json
import os
import requests

app_id = os.environ.get("ESTAT_APP_ID", "").strip()
stats_id = os.environ.get("ESTAT_IIP_STATS_DATA_ID", "").strip()
if not app_id or not stats_id:
    print(json.dumps({"ok": False, "reason": "missing_env"}))
    raise SystemExit(0)

meta_resp = requests.get(
    "https://api.e-stat.go.jp/rest/3.0/app/json/getMetaInfo",
    params={"appId": app_id, "statsDataId": stats_id},
    timeout=30,
)
meta_resp.raise_for_status()
class_objs = (
    meta_resp.json()
    .get("GET_META_INFO", {})
    .get("METADATA_INF", {})
    .get("CLASS_INF", {})
    .get("CLASS_OBJ", [])
)
if isinstance(class_objs, dict):
    class_objs = [class_objs]

summary = {}
for obj in class_objs:
    obj_id = obj.get("@id")
    if obj_id not in ("TAB", "CAT01", "TIME"):
        continue
    classes = obj.get("CLASS", [])
    if isinstance(classes, dict):
        classes = [classes]
    sample = [
        {"code": c.get("@code"), "name": c.get("@name"), "level": c.get("@level")}
        for c in classes[:15]
    ]
    summary[obj_id] = {"total": len(classes), "sample": sample}

print(json.dumps(summary, ensure_ascii=False))

