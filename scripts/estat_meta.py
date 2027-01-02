import json
import os
import requests

app_id = os.environ.get("ESTAT_APP_ID", "").strip()
stats_id = os.environ.get("ESTAT_IIP_STATS_DATA_ID", "").strip()
resp = requests.get(
    "https://api.e-stat.go.jp/rest/3.0/app/json/getMetaInfo",
    params={"appId": app_id, "statsDataId": stats_id},
    timeout=30,
)
resp.raise_for_status()
root = resp.json().get("GET_META_INFO", {})
class_objs = root.get("METADATA_INF", {}).get("CLASS_INF", {}).get("CLASS_OBJ", [])
if isinstance(class_objs, dict):
    class_objs = [class_objs]

print(json.dumps({
    "result": root.get("RESULT"),
    "class_ids": [
        {
            "id": o.get("@id"),
            "name": o.get("@name"),
            "sample": (o.get("CLASS")[:3] if isinstance(o.get("CLASS"), list) else o.get("CLASS")),
        }
        for o in class_objs
    ],
}, ensure_ascii=False))
