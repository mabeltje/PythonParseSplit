import json
from pathlib import Path
import requests

api = "https://signcollect.nl/blendBaking/jobs.php"
credentials = json.loads(Path("blend-jobs.local.json").read_text(encoding="utf-8"))
session = requests.Session()
login = session.post(api, params={"action": "login"}, json=credentials, timeout=15)
login.raise_for_status()
writeHeaders = {"X-CSRF-Token": login.json()["csrfToken"]}

def call(method, resource, *, rowId=None, body=None, **filters):
    params = {"resource": resource, **filters}
    if rowId is not None:
        params["id"] = rowId
    response = session.request(
        method, api, params=params, json=body,
        headers=writeHeaders if method != "GET" else {}, timeout=15,
    )
    response.raise_for_status()
    return None if response.status_code == 204 else response.json()