"""Import and update the MOET essential-goods price panel."""

import argparse
from dataclasses import fields
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

import pandas as pd

from . import db
from ._moet_client import MoetClient, PriceRecord, SOURCE_URL, UAE_TIMEZONE
from .portable_sheet_writer import write_payload_sheet


PRICES = "detail.moet_prices"
PUBLICATIONS = "detail.moet_price_publications"
DECIMAL_TYPES = {"quantity": (7, 3), "standardized_price": (18, 5), "price_aed": (6, 3)}
PRODUCT_FIELDS = tuple(field.name for field in fields(PriceRecord))
PRICE_TYPES = {"publication_date": "DATE", **{
    name: f"DECIMAL{DECIMAL_TYPES[name]}" if name in DECIMAL_TYPES else "VARCHAR"
    for name in PRODUCT_FIELDS
}}
PUBLICATION_TYPES = {
    "publication_date": "DATE", "source_updated_at": "VARCHAR",
    "collected_at": "VARCHAR", "source_url": "VARCHAR",
}
PRICE_COLUMNS = ", ".join(PRICE_TYPES)
PUBLICATION_COLUMNS = ", ".join(PUBLICATION_TYPES)
SHEET = "日度_MOET必需品价格"
LABEL = "阿联酋经济与旅游部（MOET）必需品价格平台"
INDICATORS = (
    ("MOET必需品价格_商品门店报价数", "条"),
    ("MOET必需品价格_商品数", "种"),
    ("MOET必需品价格_门店数", "家"),
)


def _ensure_schema(con):
    con.execute("CREATE SCHEMA IF NOT EXISTS detail")
    price_columns = ", ".join(f"{name} {kind}" for name, kind in PRICE_TYPES.items())
    con.execute(f"CREATE TABLE IF NOT EXISTS {PRICES} ({price_columns}, "
                "PRIMARY KEY (publication_date, product_id, branch_id))")
    publication_columns = ", ".join(f"{name} {kind}" for name, kind in PUBLICATION_TYPES.items())
    con.execute(f"CREATE TABLE IF NOT EXISTS {PUBLICATIONS} ({publication_columns}, "
                "PRIMARY KEY (publication_date))")


def _check_types(con, table, expected, *, legacy_price=False):
    actual = {name: kind for name, kind, *_ in con.execute(f"DESCRIBE {table}").fetchall()}
    canonical = {name: kind.replace(" ", "") for name, kind in expected.items()}
    if actual == canonical:
        return
    if legacy_price and actual == {**canonical, "standardized_price": "DECIMAL(8,5)"}:
        return
    raise ValueError(f"Unexpected MOET archive schema: {table}")


def _aware_timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("MOET provenance timestamp requires a timezone")
    return stamp


def import_history(con, path, *, from_htfa=False):
    """Import immutable dates from a read-only PriceMonitor or HTFA archive."""
    archive = str(Path(path).resolve(strict=True)).replace("'", "''")
    prices = f"moet_archive.{PRICES}" if from_htfa else "moet_archive.main.prices_panel"
    publications = (f"moet_archive.{PUBLICATIONS}" if from_htfa
                    else "moet_archive.main.collection_metadata")
    con.execute(f"ATTACH '{archive}' AS moet_archive (READ_ONLY)")
    try:
        _check_types(con, prices, PRICE_TYPES, legacy_price=not from_htfa)
        _check_types(con, publications, PUBLICATION_TYPES)
        dates = dict(con.execute(f"SELECT publication_date, count(*) FROM {prices} GROUP BY 1").fetchall())
        if not dates or None in dates:
            raise ValueError("MOET archive has no valid publication dates")
        if not from_htfa:
            versions = con.execute("SELECT source_updated_at FROM moet_archive.main.monitor_metadata").fetchall()
            if len(versions) != 1 or _aware_timestamp(versions[0][0]).astimezone(UAE_TIMEZONE).date() != max(dates):
                raise ValueError("MOET archive version does not match its latest publication")
        if con.execute(f"SELECT EXISTS (SELECT 1 FROM {prices} WHERE "
                       "product_id IS NULL OR trim(product_id) = '' OR "
                       "branch_id IS NULL OR trim(branch_id) = '' OR "
                       "quantity IS NULL OR quantity < 0 OR standardized_price IS NULL OR "
                       "standardized_price < 0 OR price_aed IS NULL OR price_aed < 0)").fetchone()[0]:
            raise ValueError("Invalid MOET archive key, quantity or price")
        provenance = {}
        for day, version, collected, url in con.execute(f"SELECT {PUBLICATION_COLUMNS} FROM {publications}").fetchall():
            if day not in dates or day in provenance or bool(version) != bool(collected):
                raise ValueError("Invalid MOET archive publication provenance")
            if version:
                source_time = _aware_timestamp(version)
                if source_time.astimezone(UAE_TIMEZONE).date() != day or _aware_timestamp(collected) < source_time:
                    raise ValueError("Invalid MOET archive publication timestamp")
            parsed_url = urlparse(url or "")
            if parsed_url.scheme != "https" or parsed_url.hostname != "www.moet.gov.ae":
                raise ValueError("Invalid MOET archive source URL")
            provenance[day] = (version, collected, url)
        if from_htfa and set(dates) != set(provenance):
            raise ValueError("HTFA MOET archive requires provenance rows for every publication date")

        with db.transaction(con):
            _ensure_schema(con)
            existing_dates = {row[0] for row in con.execute(f"SELECT publication_date FROM {PUBLICATIONS}").fetchall()}
            overlap = sorted(existing_dates & dates.keys())
            if overlap:
                _validate_overlap(con, prices, dates, overlap)
            inserted_dates = sorted(dates.keys() - existing_dates)
            if inserted_dates:
                con.execute(f"INSERT INTO {PRICES} ({PRICE_COLUMNS}) SELECT {PRICE_COLUMNS} "
                            f"FROM {prices} WHERE publication_date IN (SELECT unnest(?))", [inserted_dates])
                con.executemany(f"INSERT INTO {PUBLICATIONS} VALUES (?, ?, ?, ?)", [
                    (day, *provenance.get(day, (None, None, SOURCE_URL))) for day in inserted_dates
                ])
            _sync_dictionary(con, max(existing_dates | dates.keys()))
        return {"rows": sum(dates.values()), "inserted": sum(dates[day] for day in inserted_dates),
                "publications": len(dates), "first": min(dates), "last": max(dates)}
    finally:
        con.execute("DETACH moet_archive")


def _validate_overlap(con, archive, dates, overlap):
    existing = dict(con.execute(f"SELECT publication_date, count(*) FROM {PRICES} "
                                "WHERE publication_date IN (SELECT unnest(?)) GROUP BY 1", [overlap]).fetchall())
    if existing != {day: dates[day] for day in overlap} or con.execute(f"""
        SELECT EXISTS (SELECT {PRICE_COLUMNS} FROM {archive} WHERE publication_date IN (SELECT unnest(?))
        EXCEPT ALL
        SELECT {PRICE_COLUMNS} FROM {PRICES} WHERE publication_date IN (SELECT unnest(?)))
    """, [overlap, overlap]).fetchone()[0]:
        raise ValueError("MOET archive conflicts with existing publication dates")


def _sync_dictionary(con, latest):
    db.upsert_dictionary_rows(con, [
        {"indicator_name": name, "unit": unit, "frequency": "日度", "source": LABEL,
         "type": "价格", "industry": "消费", "updated_at": latest}
        for name, unit in INDICATORS
    ])


def _download(client, version):
    records = client.fetch_snapshot()
    if not records or client.fetch_source_updated_at() != version:
        raise ValueError("MOET snapshot is empty or its version changed during download")
    for name, (precision, scale) in DECIMAL_TYPES.items():
        for record in records:
            value = Decimal(getattr(record, name))
            if not value.is_finite() or value < 0 or value.as_tuple().exponent < -scale or value.adjusted() >= precision - scale:
                raise ValueError(f"MOET {name} value {value} exceeds DECIMAL({precision},{scale})")
    return records


def update(con, *, force=False, skip_download=False):
    """Append only a new, completely validated Dubai publication date."""
    latest = None
    if db.table_exists(con, PUBLICATIONS):
        latest = con.execute(f"SELECT max(publication_date) FROM {PUBLICATIONS}").fetchone()[0]
    if skip_download:
        if latest is None:
            raise ValueError("No archived MOET publication available for offline merge")
        return {"status": "ok", "rows": 0, "note": f"Offline merge from DuckDB through {latest}"}
    client = MoetClient()
    version = client.fetch_source_updated_at()
    day = version.astimezone(UAE_TIMEZONE).date()
    if latest is not None and day < latest:
        raise ValueError(f"MOET publication date regressed from {latest} to {day}")
    if latest == day:
        return {"status": "ok", "rows": 0, "note": f"MOET publication date unchanged: {day}"}

    records = _download(client, version)
    frame = pd.DataFrame.from_records((record.as_dict() for record in records), columns=PRODUCT_FIELDS)
    con.register("moet_snapshot_input", frame)
    try:
        with db.transaction(con):
            _ensure_schema(con)
            con.execute(f"INSERT INTO {PRICES} ({PRICE_COLUMNS}) "
                        f"SELECT ?, {', '.join(PRODUCT_FIELDS)} FROM moet_snapshot_input", [day])
            con.execute(f"INSERT INTO {PUBLICATIONS} VALUES (?, ?, ?, ?)",
                        [day, version.isoformat(), datetime.now(UAE_TIMEZONE).isoformat(), SOURCE_URL])
            _sync_dictionary(con, day)
    finally:
        con.unregister("moet_snapshot_input")
    return {"status": "ok", "rows": len(records), "note": f"MOET publication {day}: appended {len(records)} prices"}


def coverage(con):
    return con.execute(f"SELECT publication_date, count(*), count(DISTINCT product_id), "
                       f"count(DISTINCT branch_id) FROM {PRICES} GROUP BY 1 ORDER BY 1").fetchall()


def merge(workbook_path, *, database=None):
    """Rebuild the workbook's daily coverage indicators from DuckDB."""
    with db.connect(database, read_only=True) as con:
        rows = coverage(con)
    if not rows:
        raise ValueError("No MOET publications to write to the workbook")
    payload = {
        "source": LABEL, "frequency": "日度", "updated_at": rows[-1][0].isoformat(),
        "dictionary_sheet_name": "指标字典", "number_format": "#,##0", "column_width": 32,
        "period_format": "day", "metadata_labels": ["指标名称", "频率", "单位", "来源", "更新时间"],
        "indicators": [{"name": name, "unit": unit, "type": "价格", "industry": "消费"}
                       for name, unit in INDICATORS],
        "records": [{"period": day.isoformat(), "values": counts} for day, *counts in rows],
    }
    with TemporaryDirectory(prefix="htfa-moet-") as directory:
        path = Path(directory) / "sheet.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        write_payload_sheet("write_indicator_sheet.ps1", workbook_path, path, SHEET)
    return {"status": "ok", "rows": len(rows), "sheet": SHEET}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--probe", action="store_true", help="Validate a full live snapshot without storing it")
    operation.add_argument("--import-history", type=Path, help="Import a read-only PriceMonitor DuckDB archive")
    args = parser.parse_args()
    if args.probe:
        client = MoetClient()
        version = client.fetch_source_updated_at()
        records = _download(client, version)
        print(f"MOET publication {version.date()}: {len(records)} validated product-branch prices")
        return
    from .paths import ASSETS_DIR, DATA_DIR, WORKBOOK_PATH
    from .publish_report import publish_workbook
    from .uae_metadata import sync_workbook_dictionary

    if DATA_DIR == ASSETS_DIR:
        parser.error("HTFA_UAE_DATA_DIR must name an isolated candidate directory")
    with db.connect() as con:
        db.init_schema(con)
        print(import_history(con, args.import_history))
    print(merge(WORKBOOK_PATH))
    sync_workbook_dictionary(WORKBOOK_PATH)
    with db.connect() as con:
        print(publish_workbook(con, WORKBOOK_PATH))


if __name__ == "__main__":
    main()
