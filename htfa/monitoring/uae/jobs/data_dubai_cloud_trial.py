"""Run authenticated Data Dubai data through existing HTFA code in an isolated candidate.

The default uses bounded samples and is NOT a complete-history validation.
Full scans are manual, bounded and read-only with respect to GitHub Releases.
No raw data, credentials, DuckDB or workbook are uploaded as artifacts.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import shutil
from datetime import date
from pathlib import Path

import requests

from .data_dubai_api import ApiClient, ApiError, DATE_FIELDS, FIELDS, download_csv
from .verify_data_dubai_access import DATASETS


def _combine_samples(source, paths, output):
    key = DATASETS[source][1]
    seen = set()
    with output.open("w", encoding="utf-8", newline="") as dst:
        writer = csv.DictWriter(dst, fieldnames=FIELDS[source])
        writer.writeheader()
        for path in paths:
            with path.open(encoding="utf-8", newline="") as src:
                for row in csv.DictReader(src):
                    if row[key] not in seen:
                        writer.writerow(row)
                        seen.add(row[key])
    return len(seen)


def query_probe(client, source):
    """Report date coverage samples and experimentally check filter semantics."""
    date_field = DATE_FIELDS[source]
    latest = client.page(source, page=1, page_size=5, order_by=date_field, order_dir="desc")
    oldest = client.page(source, page=1, page_size=5, order_by=date_field, order_dir="asc")
    def valid_dates(rows):
        result = []
        for row in rows:
            try:
                parsed = date.fromisoformat(str(row.get(date_field))[:10])
            except ValueError:
                continue
            if parsed.year >= 1900:
                result.append(parsed.isoformat())
        return result

    newest = valid_dates(latest)
    earliest = valid_dates(oldest)
    result = {"latest_date_sample": max(newest, default=None), "earliest_date_sample": min(earliest, default=None)}
    if newest or earliest:
        day = max(newest or earliest)
        result["filter_test_day"] = day
        for label, expression in (("date_equal", f"{date_field}='{day}'"),
                                  ("date_ge", f"{date_field}>='{day}'")):
            try:
                rows = client.page(source, page=1, page_size=5, filter_expr=expression)
                dates = [str(row[date_field])[:10] for row in rows if row.get(date_field)]
                predicate = (lambda value: value == day) if label == "date_equal" else (lambda value: value >= day)
                result[label] = {"status": "ok" if dates and len(dates) == len(rows)
                                 and all(predicate(value) for value in dates) else "unverified",
                                 "rows": len(rows)}
            except ApiError as exc:
                result[label] = {"status": "error", "reason": str(exc)}
    return result


def _pipeline(source, raw_path, con):
    """Use production aggregation functions; only the isolated DB may be changed."""
    from . import db, source_ded, source_dld, source_dubai_customs_air as customs

    if source == "ded":
        aggregate = source_ded.aggregate_snapshots([raw_path])
        stats = aggregate["stats"]
        if aggregate["date_col"] != "issue_date" or aggregate["type_col"] != "legal_type_desc_en":
            raise ValueError("DED date or legal-form semantics changed")
        monthly = source_ded._ded_monthly_rows(stats)
        by_type = source_ded._ded_by_type_rows(stats)
        if not monthly or not by_type:
            raise ValueError("DED sample produced no observations")
        db.merge_observations(con, "ded_monthly", monthly, ("month", "series"))
        db.merge_observations(con, "ded_monthly_by_type", by_type, ("month", "legal_form"), value_column="records")
        spec = source_ded._sheet_spec(con)
        # Read-only trial metadata; the production dictionary is not modified.
        spec["metadata"] = {name: {"frequency": "月", "unit": "个", "source": "DED"} for name in spec["indicators"]}
        return [spec], {"parsed_rows": stats["parsed"], "observations": len(monthly), "legal_form_rows": len(by_type)}
    if source == "dld":
        con.execute(source_dld._transactions_ddl(raw_path))
        source_dld._assert_transaction_id_unique(con)
        weekly = source_dld.to_weekly_table_rows(source_dld._fetch_raw_weekly(con))
        monthly = source_dld.build_sales_monthly(con)
        db.replace(con, "dld_investment_pipeline_weekly", weekly)
        db.replace(con, "dld_sales_monthly", monthly)
        return source_dld.sheet_specs(con), {"weekly_rows": len(weekly), "sales_rows": len(monthly)}
    customs.RAW_DIR.mkdir(parents=True, exist_ok=True)
    gz_path = raw_path.with_suffix(".csv.gz")
    with raw_path.open("rb") as src, gzip.open(gz_path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    rows, stats = customs.collect_rows([gz_path])
    quality = customs.build_quality_report(rows, stats)
    # A disconnected sample is intentionally incomplete. Report the existing
    # full-history quality checks without weakening or invoking production update.
    con.execute("""CREATE TABLE IF NOT EXISTS dubai_airway_bill_monthly (
        period DATE, indicator VARCHAR, value DECIMAL(28,3), source_file VARCHAR,
        PRIMARY KEY(period, indicator))""")
    db.replace(con, "dubai_airway_bill_monthly", rows)
    db.upsert_dictionary_rows(con, customs._dictionary_rows())
    spec = customs._sheet_spec(con)
    from .workbook_sheet_writer import read_indicator_metadata
    spec["metadata"] = read_indicator_metadata(con, spec["indicators"])
    return [spec], {"observations": len(rows), "raw_rows": stats["rows_read"],
                    "full_history_quality": quality["status"],
                    "failed_checks": [item["name"] for item in quality["checks"] if not item["passed"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=tuple(DATASETS), required=True)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--max-pages", type=int, default=2000)
    parser.add_argument("--page-size", type=int, default=1000)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    if args.full and (args.baseline is None or not args.baseline.is_file()):
        parser.error("Full scans require a verified published baseline")
    from . import db
    from .paths import DATA_DIR, DB_PATH, WORKBOOK_PATH
    from htfa.monitoring.uae.contracts.paths import ASSETS_DIR
    from .workbook_sheet_writer import write_indicator_sheets
    from openpyxl import Workbook, load_workbook

    # Reject pre-existing DBs: even a mistaken invocation must not alter a baseline.
    runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    if DATA_DIR == ASSETS_DIR.resolve() or not DATA_DIR.is_relative_to(runner_temp) or DB_PATH.exists():
        parser.error("Cloud trial requires a fresh isolated HTFA_UAE_DATA_DIR inside RUNNER_TEMP")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    source = args.source
    report = {"environment": os.environ.get("DATA_DUBAI_ENV", "STG"), "source": source, "sample_only": not args.full, "publication_permitted": False, "status": "error"}
    try:
        with requests.Session() as session:
            session.trust_env = False
            client = ApiClient.from_environment(session)
            raw = DATA_DIR / "sample.csv"
            if args.full:
                report["download"] = download_csv(client, source, raw, max_pages=args.max_pages, page_size=args.page_size)
            else:
                first, last = DATA_DIR / "asc.csv", DATA_DIR / "desc.csv"
                report["downloads"] = [
                    download_csv(client, source, first, sample_pages=2, page_size=args.page_size, order_dir="asc"),
                    download_csv(client, source, last, sample_pages=2, page_size=args.page_size, order_dir="desc"),
                ]
                report["sample_distinct_rows"] = _combine_samples(source, [first, last], raw)
            print(json.dumps({"source": source, "stage": "download_verified", "download_rows": report.get("sample_distinct_rows", report.get("download", {}).get("rows"))}), flush=True)
            try:
                report["query_probe"] = query_probe(client, source)
            except ApiError as exc:
                report["query_probe"] = {"status": "error", "reason": str(exc)}
        workbook = Workbook()
        workbook.save(WORKBOOK_PATH)
        workbook.close()
        with db.connect() as con:
            db.init_schema(con)
            specs, stats = _pipeline(source, raw, con)
            report["database"] = stats
            if args.full:
                from .data_dubai_history_audit import compare_history
                report["history_comparison"] = compare_history(con, args.baseline, source)
        # If a bounded sample cannot generate every sheet, do not fabricate values.
        report["empty_sheets"] = [spec["name"] for spec in specs if not spec["rows"]]
        valid_specs = [spec for spec in specs if spec["rows"]]
        if not valid_specs:
            raise ValueError("Sample produced no workbook observations")
        report["workbook"] = write_indicator_sheets(WORKBOOK_PATH, valid_specs)
        with WORKBOOK_PATH.open("rb") as stream:
            from zipfile import ZipFile
            with ZipFile(stream) as zipped:
                if zipped.testzip() is not None:
                    raise ValueError("Invalid workbook ZIP")
        check = load_workbook(WORKBOOK_PATH, read_only=True)
        try:
            if not all(name in check.sheetnames for name in report["workbook"]):
                raise ValueError("Workbook sheet verification failed")
        finally:
            check.close()
        history_ok = not args.full or (
            report["history_comparison"]["status"] == "ok"
            and stats.get("full_history_quality", "ok") in {"ok", "passed", "pass"}
        )
        report["status"] = "ok" if not report["empty_sheets"] and history_ok else "partial"
    except ApiError as exc:
        report["error"] = str(exc)
    except Exception as exc:
        # Database/CSV exceptions can include raw records: do not serialize them.
        report["error"] = type(exc).__name__
    finally:
        print(json.dumps(report, ensure_ascii=False), flush=True)
        (runner_temp / "data-dubai-trial.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    raise SystemExit(0 if report["status"] == "ok" else 1)


if __name__ == "__main__":
    main()
