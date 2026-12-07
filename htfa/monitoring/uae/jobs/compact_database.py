"""Rebuild the UAE DuckDB and verify that every stored value is preserved."""

import argparse
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import duckdb

from htfa.monitoring.uae.data.snapshot_store import DATABASE_NAME, WORKBOOK_NAME, REPOSITORY, ReleaseStore

from .history_validation import quote
from .paths import DB_PATH


CATALOG_OBJECTS = {
    "schemas": ("schema_name, comment, tags, sql", "NOT internal"),
    "tables": ("schema_name, table_name, comment, tags, sql", "NOT internal"),
    "views": ("schema_name, view_name, comment, tags, sql", "NOT internal"),
    "indexes": ("schema_name, index_name, table_name, comment, tags, is_unique, sql", "TRUE"),
    "sequences": ("schema_name, sequence_name, comment, tags, last_value, sql", "TRUE"),
    "types": ("schema_name, type_name, logical_type, comment, tags, labels", "NOT internal"),
    "functions": ("schema_name, function_name, function_type, comment, parameters, macro_definition", "NOT internal"),
    "columns": ("schema_name, table_name, column_index, column_name, comment, column_default, is_nullable, data_type", "NOT internal"),
    "constraints": ("schema_name, table_name, constraint_type, constraint_text, constraint_column_names, referenced_table, referenced_column_names", "TRUE"),
}


def _attach(con, path, alias, *, read_only):
    escaped = str(Path(path).resolve()).replace("'", "''")
    mode = " (READ_ONLY)" if read_only else ""
    con.execute(f"ATTACH '{escaped}' AS {alias}{mode}")


def _assert_equal(con, previous, candidate, label):
    if con.execute(f"SELECT EXISTS (({previous} EXCEPT ALL {candidate}) UNION ALL "
                   f"({candidate} EXCEPT ALL {previous}))").fetchone()[0]:
        raise ValueError(f"Compaction changed {label}")


def validate_copy(con):
    """Check catalog definitions and exact multisets of rows in both attached databases."""
    for category, (columns, scope) in CATALOG_OBJECTS.items():
        query = f"SELECT {columns} FROM duckdb_{category}() WHERE ({scope}) AND database_name = "
        _assert_equal(con, query + "'previous'", query + "'candidate'", f"catalog {category}")

    tables = con.execute("SELECT schema_name, table_name FROM duckdb_tables() "
                         "WHERE database_name = 'previous' AND NOT internal ORDER BY 1, 2").fetchall()
    for schema, table in tables:
        name = f"{quote(schema)}.{quote(table)}"
        _assert_equal(con, f"SELECT * FROM previous.{name}", f"SELECT * FROM candidate.{name}", f"rows in {name}")
    return len(tables)


def compact(database, candidate):
    """Build a fresh database with the same data, constraints, indexes and views."""
    database, candidate = Path(database), Path(candidate)
    if not database.is_file():
        raise FileNotFoundError(database)
    if candidate.exists():
        raise FileExistsError(candidate)
    with duckdb.connect(":memory:", config={"threads": "4"}) as con:
        con.execute("SET enable_progress_bar = false")
        _attach(con, database, "previous", read_only=True)
        _attach(con, candidate, "candidate", read_only=False)
        con.execute("COPY FROM DATABASE previous TO candidate")
        checked = validate_copy(con)
        con.execute("DETACH candidate")
    return {"before_bytes": database.stat().st_size, "after_bytes": candidate.stat().st_size,
            "tables_verified": checked}


def compact_local(database, *, install=False):
    from htfa.monitoring.energy_supply.jobs.publish import publication_lock

    database = Path(database).resolve()
    with publication_lock(database), TemporaryDirectory(prefix="uae-compact-", dir=database.parent) as folder:
        candidate = Path(folder) / database.name
        result = compact(database, candidate)
        result["installed"] = install and result["after_bytes"] < result["before_bytes"]
        if result["installed"]:
            os.replace(candidate, database)
    return result


def compact_release(store):
    previous = store.current()
    if previous is None:
        raise FileNotFoundError("No current UAE Release snapshot to compact")
    with TemporaryDirectory(prefix="uae-compact-release-") as folder:
        original = Path(folder) / "original"
        candidate = Path(folder) / "compact"
        original.mkdir()
        candidate.mkdir()
        store.download(previous, original, include_workbook=True)
        result = compact(original / DATABASE_NAME, candidate / DATABASE_NAME)
        result["published"] = result["after_bytes"] < result["before_bytes"]
        if result["published"]:
            shutil.copy2(original / WORKBOOK_NAME, candidate / WORKBOOK_NAME)
            snapshot = store.publish(candidate, previous=previous)
            result.update(sha256=snapshot.sha256, archive_bytes=snapshot.size)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", help="Install a smaller, fully verified local copy")
    mode.add_argument("--publish-release", action="store_true", help="Compact the current GitHub Release")
    args = parser.parse_args()
    if args.publish_release:
        token = os.environ.get("GH_TOKEN")
        if not token:
            parser.error("GH_TOKEN is required to publish the Release")
        result = compact_release(ReleaseStore(os.environ.get("GITHUB_REPOSITORY") or REPOSITORY, token=token))
    else:
        result = compact_local(DB_PATH, install=args.install)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
