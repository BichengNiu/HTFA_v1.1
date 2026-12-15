"""Compare one UAE-side production DLD page with the official historical CSV."""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from .data_dubai_api import ApiClient, ApiError

COLUMNS = {"transaction_id", "instance_date", "actual_worth", "trans_group_en"}


def _date(value):
    value = str(value or "").strip()
    for pattern in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value[:10], pattern).date()
        except ValueError:
            pass
    return None


def _signature(row):
    worth = str(row.get("actual_worth") if row.get("actual_worth") is not None else "").strip()
    try:
        amount = Decimal(worth) if worth else None
    except InvalidOperation:
        raise ApiError("Invalid DLD transaction value") from None
    if amount is not None and not amount.is_finite():
        raise ApiError("Invalid DLD transaction value")
    kind = str(row.get("trans_group_en") or "").strip().casefold()
    return kind, amount


def _day_rows(rows, day, *, reject_other_dates):
    selected = {}
    for row in rows:
        if _date(row.get("instance_date")) != day:
            if reject_other_dates:
                raise ApiError("DLD date filter did not return only the requested day")
            continue
        key = str(row["transaction_id"] if row["transaction_id"] is not None else "").strip()
        if not key or key in selected:
            raise ApiError("Missing or duplicate DLD transaction ID on the sample date")
        selected[key] = _signature(row)
    return selected


def compare_sample(client, csv_path, day, *, limit=25):
    """Use exactly one API page; do not infer full coverage or publish raw rows."""
    if not 1 <= limit <= 25:
        raise ValueError("Sample limit must be between 1 and 25")
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not COLUMNS.issubset(reader.fieldnames or ()):
            raise ApiError("Official CSV is missing required DLD columns")
        expected = _day_rows(reader, day, reject_other_dates=False)
    if not expected:
        raise ApiError("No reference records on this date; no API request made")
    following = day + timedelta(days=1)
    predicate = f"instance_date>='{day.isoformat()}' AND instance_date<'{following.isoformat()}'"
    rows = client.page("dld", page=1, page_size=limit, filter_expr=predicate)
    sample = _day_rows(rows, day, reject_other_dates=True)
    missing = sample.keys() - expected.keys()
    mismatch = sum(sample[key] != expected[key] for key in sample.keys() & expected.keys())
    status = "matched_sample" if sample and not (missing or mismatch) else "not_validated"
    return {"date": day.isoformat(), "status": status, "api_sample_rows": len(sample),
            "csv_day_rows": len(expected), "sample_ids_missing_in_csv": len(missing),
            "sample_type_or_value_mismatches": mismatch, "publication_permitted": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--official-csv", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True,
                        help="Historical closed day covered by the official CSV (YYYY-MM-DD)")
    parser.add_argument("--uae-local", action="store_true",
                        help="Confirm this machine is physically operating from within the UAE")
    args = parser.parse_args()
    if not args.uae_local or os.getenv("GITHUB_ACTIONS") == "true":
        parser.error("Run only from a UAE host (without a proxy), not GitHub Actions")
    if args.date >= datetime.now(ZoneInfo("Asia/Dubai")).date():
        parser.error("Choose a closed historical day in UAE time")
    try:
        with requests.Session() as session:
            session.trust_env = False
            client = ApiClient(session, environment="PROD",
                               access_token=os.getenv("DATA_DUBAI_PROD_ACCESS_TOKEN", ""))
            result = compare_sample(client, args.official_csv, args.date)
    except (ApiError, OSError, UnicodeError, csv.Error) as exc:
        parser.exit(1, f"DLD pilot failed: {exc if isinstance(exc, ApiError) else type(exc).__name__}\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "matched_sample" else 1


if __name__ == "__main__":
    raise SystemExit(main())
