"""One cloud writer for UAE high-frequency sources and energy observations.

Each source runs in a separate process against a candidate pair. Failed sources
restore their checkpoint; the validated pair is installed only at the end.
"""

import argparse
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import traceback

from .paths import DATA_DIR, DB_PATH, PROJECT_ROOT, WORKBOOK_PATH
from .source_registry import SOURCES
from .history_validation import validate_history

# Quarterly and annual jobs remain manual. Energy collects AIS in its own worker.
HIGH_FREQUENCY_SOURCES = tuple(name for name in SOURCES if name not in {
    "eia_liquids", "fcsc_gdp", "fcsc_annual",
    "wdi_gcc",
})


def worker(name, *, portwatch_ready=False):
    """Run one source or final publication in its isolated process."""
    from . import db
    if name == "energy":
        from htfa.monitoring.energy_supply.jobs.publish import run
        outcome = run(publish=True, retry_only=False, portwatch_ready=portwatch_ready)
        if outcome.get("status") == "skipped_no_successful_source":
            raise RuntimeError(json.dumps(outcome, ensure_ascii=False, default=str))
        return outcome
    if name == "finalize":
        from .publish_report import publish_workbook, indicator_periods
        from .uae_metadata import sync_workbook_dictionary
        dictionary = sync_workbook_dictionary(WORKBOOK_PATH)
        with db.connect() as con:
            report = publish_workbook(con, WORKBOOK_PATH)
            periods = indicator_periods(con)
            attempts = source_attempts(con)
        return {"status": "ok", "dictionary": dictionary, "report": report,
                "indicator_periods": periods, "source_attempts": attempts}
    if name not in HIGH_FREQUENCY_SOURCES:
        raise ValueError(f"Unsupported scheduled source: {name}")
    from .update_data import run_sources
    results = run_sources([name])
    if any(item["status"] not in {"ok", "partial"} for item in results.values()):
        raise RuntimeError(json.dumps(results, ensure_ascii=False, default=str))
    module = importlib.import_module(f".source_{name}", package=__package__)
    result = module.merge(WORKBOOK_PATH)
    from .retired_sources import retire_workbook
    retire_workbook(WORKBOOK_PATH)
    if result.get("status") not in {"ok", "skipped"}:
        raise RuntimeError(f"Workbook merge failed: {result}")
    return {"status": results[name]["status"], "update": results[name], "merge": result,
            "source_results": results[name].get("source_results", {})}


def run_worker(name, directory, results_dir, *, timeout=None, portwatch_ready=False):
    """Execute a bounded worker; keep logs and structured results outside Git."""
    result_path = results_dir / f"{name}.json"
    if timeout is None:
        timeout = {"energy": 2700, "dubai_customs_air": 5400, "ded": 1800,
                   "dld": 1800, "employment": 1200, "foreign_labour": 1800,
                   "moet_prices": 1800, "dot_t100": 1800}.get(name, 600)
    # A retry must never consume a previous attempt's result.
    result_path.unlink(missing_ok=True)
    env = {**os.environ, "HTFA_UAE_DATA_DIR": str(directory),
           "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("GH_TOKEN", None)
    from .data_dubai_proxy import PROXY_KEY, SOURCES, redact, redact_result, worker_environment
    proxy = env.get(PROXY_KEY, "").strip() if name in SOURCES else ""
    try:
        env = worker_environment(name, env)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}
    try:
        with (results_dir / f"{name}.log").open("w", encoding="utf-8") as log:
            completed = subprocess.run(
                [sys.executable, "-c", "import runpy,sys;sys.path.insert(0,'.');"
                 "runpy.run_module('htfa.monitoring.uae.jobs.daily_refresh',run_name='__main__')",
                 "--worker", name, "--result", str(result_path),
                 *(["--portwatch-ready"] if portwatch_ready else [])],
                cwd=PROJECT_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=timeout,
            )
        if result_path.exists():
            result = redact_result(json.loads(result_path.read_text(encoding="utf-8")), proxy)
        else:
            result = {"status": "error", "error": f"Worker exited {completed.returncode} without result"}
        if completed.returncode:
            result["status"] = "error"
        return result
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"Source exceeded {timeout} seconds"}
    finally:
        if proxy:
            for path in (results_dir / f"{name}.log", result_path):
                if path.is_file():
                    text = path.read_text(encoding="utf-8", errors="replace")
                    cleaned = redact(text, proxy)
                    if cleaned != text:
                        path.write_text(cleaned, encoding="utf-8")


def copy_pair(source, destination):
    for name in (DB_PATH.name, WORKBOOK_PATH.name):
        shutil.copy2(source / name, destination / name)


def record_source_attempt(database, name, outcome, started, scope):
    """Keep source-level audit evidence, including failure after data rollback."""
    from . import db
    update = outcome.get("update") or {}
    evidence = {"latest_source_period": update.get("latest_source_period"),
                "source_periods": update.get("source_periods"),
                "latest_observed_period": update.get("latest_observed_period")}
    with db.connect(database) as con:
        db.log_run(con, "daily/" + name, outcome.get("status", "error"), inputs=scope,
                   note=json.dumps(evidence, ensure_ascii=False, default=str),
                   started_at=started.replace(tzinfo=None),
                   finished_at=datetime.now(timezone.utc).replace(tzinfo=None))


def source_attempts(con):
    """Return latest attempt and successful-at time from the shared snapshot."""
    rows = con.execute(
        "SELECT source, started_at, finished_at, status, inputs, note "
        "FROM meta_source_runs WHERE starts_with(source, 'daily/') ORDER BY finished_at DESC"
    ).fetchall()
    result = {}
    for source, started, finished, status, scope, note in rows:
        name = source.removeprefix("daily/")
        item = result.setdefault(name, {"last_attempt_at": started.isoformat() + "Z",
            "last_finished_at": finished.isoformat() + "Z", "status": status,
            "scope": scope, "last_success_at": None, "period_evidence": json.loads(note)})
        if status == "ok" and item["last_success_at"] is None:
            item["last_success_at"] = finished.isoformat() + "Z"
    return result


def _deferred_retry(name, outcome):
    """One additional isolated attempt for observed intermittent source failures."""
    if outcome.get("status") != "error":
        return False
    detail = str(outcome.get("error", ""))
    if name == "dot_t100":
        return "ConnectionError" in detail or "Timeout" in detail
    if name in {"fcsc", "oil_opec"}:
        # The same official export has succeeded in isolated runs. A single
        # later attempt is bounded; no authentication or endpoint bypass.
        return any(marker in detail for marker in (
            "HTTP Error 403", "HTTP Error 429", "403 Client Error",
            "429 Client Error", "Timeout", "ConnectionError",
        ))
    if name == "moet_prices":
        return "HTTP request failed after" in detail
    return False


def refresh(results_dir, *, sources=HIGH_FREQUENCY_SOURCES, collect_energy=True, scope="unspecified"):
    """Install one validated pair while preserving every failed source baseline."""
    from htfa.monitoring.energy_supply.jobs.publish import install_pair, publication_lock
    from htfa.monitoring.energy_supply.jobs.snapshot_update import inspect, validate_progress

    results_dir = Path(results_dir).resolve()
    results_dir.mkdir(parents=True, exist_ok=True)
    summary = {"started_at": datetime.now(timezone.utc).isoformat(), "sources": {}}
    with publication_lock(DB_PATH), tempfile.TemporaryDirectory(prefix="daily-candidate-", dir=DATA_DIR) as temporary:
        candidate = Path(temporary)
        copy_pair(DATA_DIR, candidate)
        # Raw downloads remain an untracked, reusable cache. Secrets are never
        # copied into a publication, result file or log.
        cache = DATA_DIR / "raw"
        cache.mkdir(exist_ok=True)
        if os.name == "nt":
            from _winapi import CreateJunction

            CreateJunction(str(cache), str(candidate / "raw"))
        else:
            (candidate / "raw").symlink_to(cache, target_is_directory=True)
        secrets = DATA_DIR / ".env"
        if secrets.is_file():
            if os.name == "nt":
                (candidate / ".env").hardlink_to(secrets)
            else:
                (candidate / ".env").symlink_to(secrets)
        checkpoint = candidate / "checkpoint"
        checkpoint.mkdir()
        successful = []
        pending = [*sources, *(["energy"] if collect_energy else [])]
        retried = set()
        for name in pending:
            copy_pair(candidate, checkpoint)
            attempt_started = datetime.now(timezone.utc)
            print(f"[daily] {name}: started", flush=True)
            if name == "energy":
                outcome = run_worker(
                    name, candidate, results_dir, portwatch_ready="portwatch" in successful,
                )
            else:
                outcome = run_worker(name, candidate, results_dir)
            if outcome.get("status") != "error":
                try:
                    outcome["history_validation"] = validate_history(
                        checkpoint / DB_PATH.name, candidate / DB_PATH.name,
                    )
                except Exception as exc:
                    outcome = {"status": "error", "error": str(exc), "collection": outcome}
            summary["sources"][name] = outcome
            if outcome.get("status") == "error":
                # A killed DuckDB writer can leave a WAL for the rejected
                # candidate. Never replay it onto the restored checkpoint.
                (candidate / (DB_PATH.name + ".wal")).unlink(missing_ok=True)
                copy_pair(checkpoint, candidate)
                detail = outcome.get("error", "Worker failed without error details")
                print(f"[daily] {name}: failed; checkpoint restored: {detail}", flush=True)
                if name not in retried and _deferred_retry(name, outcome):
                    retried.add(name)
                    pending.append(name)
                    summary.setdefault("first_attempt_failures", {})[name] = outcome
                    print(f"[daily] {name}: queued one deferred retry", flush=True)
            else:
                successful.append(name)
                print(f"[daily] {name}: {outcome.get('status', 'ok')}", flush=True)
            record_source_attempt(candidate / DB_PATH.name, name, outcome, attempt_started, scope)
        if successful:
            final = run_worker("finalize", candidate, results_dir)
            if final.get("status") != "error":
                try:
                    final["history_validation"] = validate_history(
                        DB_PATH, candidate / DB_PATH.name, include_report=True,
                    )
                    validate_progress(inspect(DB_PATH), inspect(candidate / DB_PATH.name))
                except Exception as exc:
                    final = {"status": "error", "error": str(exc)}
            attempts = final.pop("source_attempts", None)
            if attempts is not None:
                summary["source_attempts"] = attempts
                (results_dir / "source-attempts.json").write_text(
                    json.dumps(attempts, ensure_ascii=False, indent=2), encoding="utf-8")
            periods = final.pop("indicator_periods", None)
            if periods is not None:
                (results_dir / "indicator-periods.json").write_text(
                    json.dumps(periods, ensure_ascii=False, indent=2), encoding="utf-8")
            summary["publication"] = final
            if final.get("status") == "error":
                summary["status"] = "error"
            else:
                install_pair(candidate / DB_PATH.name, candidate / WORKBOOK_PATH.name, DB_PATH, WORKBOOK_PATH)
                summary["status"] = "partial" if any(
                    result.get("status") in {"error", "partial"} or any(
                        item.get("status") == "error" for item in result.get("source_results", {}).values()
                    ) for result in summary["sources"].values()
                ) else "ok"
                summary["installed"] = True
        else:
            summary["status"] = "error"
    summary["completed_at"] = datetime.now(timezone.utc).isoformat()
    (results_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker")
    parser.add_argument("--result", type=Path)
    parser.add_argument("--portwatch-ready", action="store_true")
    parser.add_argument("--results-dir", type=Path, default=Path(".cache/daily-refresh"))
    args = parser.parse_args()
    if args.worker:
        try:
            result = worker(args.worker, portwatch_ready=args.portwatch_ready)
            code = 0
        except Exception as exc:
            traceback.print_exc()
            result = {"status": "error", "error": str(exc)}
            code = 1
        args.result.write_text(json.dumps(result, ensure_ascii=False, default=str), encoding="utf-8")
        return code
    result = refresh(args.results_dir)
    print(json.dumps(result, ensure_ascii=False, default=str))
    # Partial validated results are committed before the workflow reports a
    # failed source. A total/finalization failure never installs either asset.
    return 0 if result.get("installed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
