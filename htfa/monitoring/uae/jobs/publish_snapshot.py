"""Refresh all scheduled sources against the latest published GitHub Release snapshot."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from htfa.monitoring.uae.contracts.paths import ASSETS_DIR, PROJECT_ROOT
from htfa.monitoring.uae.data.database import published_source
from htfa.monitoring.uae.data.snapshot_store import REPOSITORY, ReleaseStore, SnapshotConflict

from .daily_refresh import HIGH_FREQUENCY_SOURCES, refresh
from .data_dubai_proxy import SOURCES as DATA_DUBAI_SOURCES
from .paths import DATA_DIR, DB_PATH, WORKBOOK_PATH


LOCAL_SOURCES = DATA_DUBAI_SOURCES | {"baker_hughes", "oil_opec", "fcsc", "moet_prices"}
# Cloud collection and full isolated snapshot validation confirmed. Use the
# same default on both hosts, so upgraded Windows jobs do not duplicate them.
VERIFIED_CLOUD_SOURCES = frozenset({"baker_hughes", "fcsc", "moet_prices"})


def verified_repository_database():
    """Materialize the LFS baseline and verify it against the checked-out commit."""
    seed_database = ASSETS_DIR / DB_PATH.name
    relative = seed_database.relative_to(PROJECT_ROOT).as_posix()
    pointer = subprocess.check_output(
        ["git", "show", f"HEAD:{relative}"], cwd=PROJECT_ROOT, text=True,
    )
    expected = next(
        line.removeprefix("oid sha256:") for line in pointer.splitlines()
        if line.startswith("oid sha256:")
    )
    subprocess.run(
        ["git", "lfs", "pull", f"--include={relative}"],
        cwd=PROJECT_ROOT,
        check=True,
    )
    with seed_database.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("Git LFS 基准数据库 SHA-256 校验失败")
    return seed_database


def seed_from_repository():
    """Use the validated Git LFS pair when the release is empty."""
    seed_database = verified_repository_database()
    seed_workbook = ASSETS_DIR / WORKBOOK_PATH.name
    with ZipFile(seed_workbook) as workbook:
        if workbook.testzip() is not None:
            raise ValueError("基准工作簿校验失败")
    published_source(seed_database)
    from htfa.monitoring.energy_supply.jobs.snapshot_update import inspect

    inspect(seed_database)
    shutil.copy2(seed_database, DB_PATH)
    shutil.copy2(seed_workbook, WORKBOOK_PATH)


def seed_moet_history():
    """Add the approved MOET archive to the current release candidate once."""
    from htfa.monitoring.energy_supply.jobs.publish import install_pair, publication_lock
    from . import db, source_moet_prices
    from .history_validation import validate_history
    from .publish_report import publish_workbook
    from .uae_metadata import sync_workbook_dictionary

    with publication_lock(DB_PATH):
        with db.connect(DB_PATH, read_only=True) as con:
            if db.table_exists(con, source_moet_prices.PUBLICATIONS):
                if con.execute(f"SELECT EXISTS (SELECT 1 FROM {source_moet_prices.PUBLICATIONS})").fetchone()[0]:
                    return
        archive = verified_repository_database()
        with TemporaryDirectory(prefix="moet-seed-", dir=DATA_DIR) as temporary:
            candidate_db = Path(temporary) / DB_PATH.name
            candidate_workbook = Path(temporary) / WORKBOOK_PATH.name
            shutil.copy2(DB_PATH, candidate_db)
            shutil.copy2(WORKBOOK_PATH, candidate_workbook)
            with db.connect(candidate_db) as con:
                result = source_moet_prices.import_history(con, archive, from_htfa=True)
            source_moet_prices.merge(candidate_workbook, database=candidate_db)
            sync_workbook_dictionary(candidate_workbook, database=candidate_db)
            with db.connect(candidate_db) as con:
                publish_workbook(con, candidate_workbook)
            validate_history(DB_PATH, candidate_db, include_report=True)
            install_pair(candidate_db, candidate_workbook, DB_PATH, WORKBOOK_PATH)
        print(f"MOET history seeded: {result}", flush=True)


def _publish_daily_once(store, results_dir, *, bootstrap=False,
                  data_dubai_only=False, local_only=False, moet_only=False, cloud_sources=()):
    cloud_sources = frozenset(cloud_sources) | VERIFIED_CLOUD_SOURCES | {"oil_opec"}
    if cloud_sources - LOCAL_SOURCES:
        raise ValueError("HTFA_UAE_CLOUD_SOURCES may list only sources eligible for Windows collection")
    # Ignore stale repository/Windows overrides for UAE-only providers.
    cloud_sources -= DATA_DUBAI_SOURCES
    if os.getenv("GITHUB_ACTIONS") == "true" and (data_dubai_only or local_only):
        raise ValueError("The local source publisher must run outside GitHub Actions")
    local = data_dubai_only or local_only
    source_group = DATA_DUBAI_SOURCES if data_dubai_only else LOCAL_SOURCES - cloud_sources
    sources = (("moet_prices",) if moet_only else
               tuple(name for name in HIGH_FREQUENCY_SOURCES if (name in source_group) == local))
    if not sources:
        raise ValueError("No sources selected for publication")
    previous = store.current()
    if previous is None:
        if not bootstrap:
            raise FileNotFoundError("未找到最近一次云端快照；首次迁移请手动选择 bootstrap")
        seed_from_repository()
        previous = store.publish(DATA_DIR, previous=None)
        print("已发布验证通过的基准快照", flush=True)
    else:
        store.download(previous, DATA_DIR, include_workbook=True)
    if "moet_prices" in sources:
        seed_moet_history()
    summary = refresh(results_dir, sources=sources, collect_energy=not (local or moet_only),
                      scope="windows" if (local or moet_only) else "cloud")
    # Report scope explicitly; an omitted Windows source is not a successful cloud source.
    summary["scope"] = {"attempted": list(sources), "local_assigned": sorted(LOCAL_SOURCES - cloud_sources),
                        "not_attempted": sorted(set(HIGH_FREQUENCY_SOURCES) - set(sources))}
    (results_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, default=str), flush=True)
    if not summary.get("installed"):
        raise RuntimeError("本次采集没有生成通过验证的快照")
    published = store.publish(DATA_DIR, previous=previous)
    return {"status": "verified", "bytes": published.size, "sha256": published.sha256}


def publish_daily(store, results_dir, **options):
    """Retry a competing publication once, always from the new verified baseline."""
    try:
        return _publish_daily_once(store, results_dir, **options)
    except SnapshotConflict:
        summary = results_dir / "summary.json"
        if summary.is_file():
            shutil.copy2(summary, results_dir / "publication-conflict-attempt-1.json")
        print("Concurrent publication detected; re-download latest baseline and recollect once", flush=True)
        return _publish_daily_once(store, results_dir, **options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", required=True, type=Path)
    parser.add_argument("--bootstrap", action="store_true")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--data-dubai-only", action="store_true")
    scope.add_argument("--local-only", action="store_true")
    scope.add_argument("--moet-only", action="store_true")
    args = parser.parse_args()
    if DATA_DIR == ASSETS_DIR:
        parser.error("HTFA_UAE_DATA_DIR 必须指向独立的云端候选目录")
    token = os.environ.get("GH_TOKEN")
    if not token:
        parser.error("缺少 GitHub Release 发布凭据")
    store = ReleaseStore(os.environ.get("GITHUB_REPOSITORY") or REPOSITORY, token=token)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cloud_sources = tuple(name.strip() for name in os.getenv("HTFA_UAE_CLOUD_SOURCES", "").split(",")
                          if name.strip())
    result = publish_daily(
        store, args.results_dir, bootstrap=args.bootstrap,
        data_dubai_only=args.data_dubai_only, local_only=args.local_only, cloud_sources=cloud_sources,
        moet_only=args.moet_only,
    )
    (args.results_dir / "remote-verification.json").write_text(
        json.dumps(result), encoding="utf-8",
    )
    print(json.dumps(result))
    if args.data_dubai_only or args.local_only:
        summary = json.loads((args.results_dir / "summary.json").read_text(encoding="utf-8"))
        if summary["status"] != "ok":
            raise SystemExit("部分本机来源采集失败，已发布通过校验的来源；请查看采集日志")


if __name__ == "__main__":
    main()
