"""Source collectors invoked exclusively by the HTFA publication job."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

import htfa.monitoring.energy_supply.data.storage as data_store
import htfa.monitoring.energy_supply.processing.ais as ais
import htfa.monitoring.energy_supply.processing.ais_history as ais_history
import htfa.monitoring.energy_supply.processing.sea_tracking as sea_tracking

logger = logging.getLogger(__name__)


def collect_once():
    sea_tracking.start_collection()
    started = datetime.now(timezone.utc)
    details, rows, inserted, snapshot = {}, [], 0, None
    status = "error"
    try:
        snapshot = ais.openwaters_snapshot(max_age_minutes=120)
        rejected = 0
        for row in snapshot.get("reports", snapshot.get("vessels", [])):
            try:
                rows.append(ais_history.normalize_report(row))
            except ValueError:
                rejected += 1
        inserted = ais_history.archive_reports(rows)
        details = {
            "source_error": snapshot.get("error"),
            "truncated": snapshot.get("truncated"),
            "requested_groups": snapshot.get("requested_groups"),
            "successful_groups": snapshot.get("successful_groups"),
            "rejected_reports": rejected,
            "inserted_reports": inserted,
            "attribution": snapshot.get("attribution"),
            "coverage": "observed AIS sample",
        }
        status = (
            "ok"
            if not snapshot.get("error")
            and not snapshot.get("truncated")
            and not rejected
            else "partial"
        )
    except Exception as exc:
        details["error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("AIS collection failed: %s", type(exc).__name__)
    finished = datetime.now(timezone.utc)
    with data_store.connect() as conn:
        conn.execute(
            "INSERT INTO collection_runs VALUES (?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex,
                "Open Waters",
                started,
                finished,
                status,
                len(rows),
                data_store.encode(details),
            ),
        )
        if not inserted:
            data_store.bump_revision("sea", conn)
    snapshot = snapshot or {
        "vessels": [],
        "error": details.get("error"),
        "fetched_at": finished.isoformat(),
    }
    if status != "ok":
        snapshot["archive_error"] = (
            details.get("error")
            or details.get("source_error")
            or "上游截断或报告未通过校验"
        )
    else:
        snapshot["archive_error"] = None
    # The map receives only the latest display positions, not an archive-sized payload.
    snapshot.pop("reports", None)
    snapshot["refresh_summary"] = {
        "fetched": len(rows),
        "inserted": inserted,
        "rejected": details.get("rejected_reports", 0),
        "truncated": bool(details.get("truncated")),
    }
    return snapshot
