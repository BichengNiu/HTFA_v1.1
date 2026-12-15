"""Read-only Data Dubai gateway and dataset preflight; never log records or credentials."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import requests

BASE_URLS = {"STG": "https://stg-apis.data.dubai", "PROD": "https://apis.data.dubai"}
TOKEN_PATH = "/secure/ssis/dubaiai/gatewaytoken/1.0.0/getAccessToken"
HEALTH_PATH = "/secure/ddads/healthcheck/1.0.0/health"
# Dataset paths and fields are matched to the existing bulk collectors.
DATASETS = {
    "ded": ("ded/ded_commerce_registry-open-api", "register_serial_number", (
        "register_serial_number", "commerce_number", "main_license_number", "issue_date",
        "commerce_register_type_desc_en", "load_timestamp")),
    "dld": ("dld/dld_transactions-open-api", "transaction_id", (
        "actual_worth", "instance_date", "load_timestamp", "project_number", "property_type_en",
        "property_usage_en", "reg_type_en", "trans_group_en", "transaction_id")),
    "dubai_customs_air": ("customs/customs_airway_bill_detail-open-api", "airwaybilldetailid", (
        "airwaybilldetailid", "airwaybillid", "createddate", "modifieddate", "destairportcitycode",
        "destairportcityid", "destairportcityname", "goodsdesc", "isactive", "numberofpieces",
        "originairportcitycode", "originairportcityid", "originairportcityname", "shipmenttypeid",
        "shipmenttypename", "volume", "volumetypeid", "volumetypename", "weight", "weighttypeid",
        "weighttypename", "load_timestamp")),
}


def _request(session, method, url, **kwargs):
    try:
        response = getattr(session, method)(url, timeout=30, allow_redirects=False, **kwargs)
    except requests.RequestException:
        return 0, None
    if response.status_code != 200:
        return response.status_code, None
    try:
        body = response.json()
    except ValueError:
        return 200, None
    if not isinstance(body, dict) or any(body.get(k) for k in ("Exception", "exception", "fault", "error")):
        return 200, None
    return 200, body


def verify_access(session, identifier: str, client_id: str, client_secret: str, *, environment="STG") -> dict:
    """Check both gateway calls and two deterministic pages per dataset. No publication."""
    if os.getenv("GITHUB_ACTIONS") == "true":
        raise ValueError("Data Dubai access checks must run on a UAE host, not GitHub Actions")
    if environment not in BASE_URLS:
        raise ValueError("DATA_DUBAI_ENV must be STG or PROD")
    if not all(isinstance(v, str) and v.strip() for v in (identifier, client_id, client_secret)):
        raise ValueError("Missing DATA_DUBAI environment-specific credentials")
    base = BASE_URLS[environment]
    status, token = _request(session, "post", base + TOKEN_PATH,
        headers={"x-DDA-SecurityApplicationIdentifier": identifier, "Content-Type": "application/json"},
        json={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret})
    access = token.get("access_token") if token else None
    if status != 200 or not isinstance(access, str) or not access:
        raise RuntimeError(f"Data Dubai OAuth HTTP {status}; no valid token")
    headers = {"Authorization": f"Bearer {access}", "Accept": "application/json"}
    health_status, health = _request(session, "get", base + HEALTH_PATH, headers=headers)
    if health_status != 200 or not health or health.get("status") != "success":
        raise RuntimeError(f"Data Dubai health HTTP {health_status}; validation failed")
    results = {}
    for name, (route, key, required) in DATASETS.items():
        pages, statuses = [], []
        for page in (1, 2):
            status, payload = _request(session, "get", base + "/open/" + route, headers=headers,
                params={"page": page, "pageSize": 5, "order_by": key, "order_dir": "asc",
                        "column": ",".join(required)})
            statuses.append(status)
            rows = payload.get("results") if payload else None
            pages.append(rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else [])
        missing = sorted({field for rows in pages for row in rows for field in required if field not in row})
        keys = [[str(row[key]) for row in rows if row.get(key) not in (None, "")] for rows in pages]
        complete = all(len(rows) == 5 for rows in pages)
        unique = all(len(set(ids)) == len(rows) for ids, rows in zip(keys, pages)) and not set(keys[0]) & set(keys[1])
        ok = statuses == [200, 200] and complete and not missing and unique
        results[name] = {"status": "ok" if ok else "error", "http_statuses": statuses,
                         "page_counts": list(map(len, pages)), "missing_fields": missing,
                         "distinct_keys": unique}
    return {"environment": environment, "status": "ok" if all(r["status"] == "ok" for r in results.values()) else "error",
            "health_http": health_status, "sources": results, "publication_permitted": False}


def main() -> None:
    environment = os.environ.get("DATA_DUBAI_ENV", "STG")
    with requests.Session() as session:
        session.trust_env = False
        result = verify_access(session, os.environ.get("DATA_DUBAI_IDENTIFIER", ""),
                               os.environ.get("DATA_DUBAI_API_KEY", ""),
                               os.environ.get("DATA_DUBAI_API_SECRET", ""), environment=environment)
    output = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "data-dubai-api-access.json"
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result), flush=True)
    raise SystemExit(0 if result["status"] == "ok" else 1)


if __name__ == "__main__":
    main()
