"""Read-only production window reconciliation and published-history comparison."""
from __future__ import annotations

import argparse
import json
import os
from datetime import date, timedelta
from pathlib import Path

import requests

from .data_dubai_api import ApiClient, ApiError, DATE_FIELDS, _digest
from .verify_data_dubai_access import DATASETS


HISTORY_TABLES = {
    "ded": [("ded_monthly", ("month", "series"))],
    "dld": [("dld_sales_monthly", ("period", "indicator")),
            ("dld_investment_pipeline_weekly", ("week_end",)),
            ("detail.dld_transactions", ("transaction_id",))],
    "dubai_customs_air": [("dubai_airway_bill_monthly", ("period", "indicator"))],
}


def compare_history(con, baseline, source):
    """Fail if any published historical key disappears; not a completeness proof."""
    path = str(Path(baseline).resolve()).replace("'", "''")
    con.execute(f"ATTACH '{path}' AS published_baseline (READ_ONLY)")
    result = {}
    try:
        for table, keys in HISTORY_TABLES[source]:
            target = table if "." in table else "main." + table
            cols = ", ".join(keys)
            missing = con.execute(f"""
                SELECT count(*) FROM (
                    SELECT {cols} FROM published_baseline.{target}
                    EXCEPT
                    SELECT {cols} FROM {target}
                )
            """).fetchone()[0]
            old = con.execute(f"SELECT count(*) FROM published_baseline.{target}").fetchone()[0]
            new = con.execute(f"SELECT count(*) FROM {target}").fetchone()[0]
            result[table] = {"baseline_rows": old, "candidate_rows": new, "missing_baseline_keys": missing}
    finally:
        con.execute("DETACH published_baseline")
    return {"status": "ok" if all(x["missing_baseline_keys"] == 0 and x["candidate_rows"] >= x["baseline_rows"]
                                     for x in result.values()) else "failed",
            "tables": result, "authoritative_count_verified": False}


def scan_window(client, source, start, end, *, page_size=1000, max_pages=100):
    field = DATE_FIELDS[source]
    key = DATASETS[source][1]
    expr = f"{field}>='{start.isoformat()}' AND {field}<'{end.isoformat()}'"
    records = {}
    for page in range(1, max_pages + 1):
        rows = client.page(source, page=page, page_size=page_size, filter_expr=expr)
        if not rows:
            return records
        for row in rows:
            try:
                day = date.fromisoformat(str(row[field])[:10])
            except (TypeError, ValueError):
                raise ApiError("Invalid date in filtered window") from None
            if not start <= day < end:
                raise ApiError("Date filter returned an out-of-window record")
            identifier = str(row[key])
            if identifier in records:
                raise ApiError("Duplicate key in filtered window")
            records[identifier] = _digest([row])
        if len(rows) < page_size:
            # Do not assume a short response proves exhaustion.
            tail = client.page(source, page=page + 1, page_size=page_size, filter_expr=expr)
            if tail:
                raise ApiError("Nonempty page after short page")
            return records
    raise ApiError("Window scan page budget exhausted")


def verify_windows(client, source, start, middle, end, *, page_size=1000, max_pages=100):
    kwargs = {"page_size": page_size, "max_pages": max_pages}
    whole = scan_window(client, source, start, end, **kwargs)
    left = scan_window(client, source, start, middle, **kwargs)
    right = scan_window(client, source, middle, end, **kwargs)
    repeated = scan_window(client, source, start, end, **kwargs)
    partition_matches = not (left.keys() & right.keys()) and whole == (left | right)
    repeat_matches = whole == repeated
    return {"start": str(start), "middle": str(middle), "end_exclusive": str(end),
            "whole_rows": len(whole), "left_rows": len(left), "right_rows": len(right),
            "partition_matches": partition_matches, "repeat_matches": repeat_matches,
            "status": "ok" if whole and left and right and partition_matches and repeat_matches else "failed",
            "change_watermark_verified": False, "publication_permitted": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=tuple(DATASETS), required=True)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--baseline-directory", type=Path)
    args = parser.parse_args()
    if args.baseline_directory:
        from htfa.monitoring.uae.data.snapshot_store import ReleaseStore
        store = ReleaseStore(token=os.environ["GH_TOKEN"])
        snapshot = store.current()
        if snapshot is None:
            raise SystemExit("No published baseline")
        args.baseline_directory.mkdir(parents=True, exist_ok=True)
        store.download(snapshot, args.baseline_directory)
        print(json.dumps({"baseline_verified": True, "sha256": snapshot.sha256}), flush=True)
        return
    start = args.start or date.today() - timedelta(days=14)
    report = {"source": args.source, "status": "error", "publication_permitted": False}
    try:
        with requests.Session() as session:
            session.trust_env = False
            client = ApiClient.from_environment(session)
            report.update(verify_windows(client, args.source, start,
                          start + timedelta(days=1), start + timedelta(days=2)))
    except ApiError as exc:
        report["error"] = str(exc)
    except Exception as exc:
        report["error"] = type(exc).__name__
    finally:
        print(json.dumps(report), flush=True)
        (Path(os.environ["RUNNER_TEMP"]) / "data-dubai-incremental-audit.json").write_text(
            json.dumps(report, indent=2), encoding="utf-8")
    raise SystemExit(0 if report["status"] == "ok" else 1)


if __name__ == "__main__":
    main()
