"""Publish energy views from the UAE PortWatch collector's daily facts."""

import uuid

from htfa.monitoring.energy_supply.contracts.records import CHOKE_METRICS, PORT_METRICS
from htfa.monitoring.energy_supply.data import queries, storage
from htfa.monitoring.energy_supply.data.portwatch_client import request_budget
from htfa.monitoring.energy_supply.processing import portwatch, portwatch_history
from htfa.monitoring.uae.jobs import source_portwatch as source


def collect_kind(kind, now):
    """Reuse common observations and collect only the additional regional ports."""
    if kind == "ports":
        catalog = portwatch.port_catalog(read=source.query_arcgis)
        ids = sorted(
            row["portid"] for row in catalog if portwatch.has_independent_statistics(row)
        )
        table = "detail.portwatch_uae_daily"
        service = source.PORTS_SERVICE
        metrics = PORT_METRICS
    else:
        catalog = portwatch.chokepoint_catalog(read=source.query_arcgis)
        ids = sorted(row["portid"] for row in catalog)
        table = "detail.portwatch_chokepoint_daily"
        service = source.CHOKEPOINT_SERVICE
        metrics = CHOKE_METRICS

    with storage.connect() as con:
        result = con.execute(
            f"SELECT * FROM {table} WHERE portid IN (SELECT unnest(?)) ORDER BY portid, date",
            [ids],
        )
        columns = ["ISO3" if col[0] == "iso3" else col[0] for col in result.description]
        rows = [dict(zip(columns, values)) for values in result.fetchall()]
    if not rows:
        raise ValueError(f"{kind}: shared PortWatch facts are empty")
    end = max(row["date"] for row in rows)
    _, previous_end = queries.portwatch_date_bounds(kind)
    if end > now.date() or (previous_end and end < previous_end):
        raise ValueError(f"{kind}: shared PortWatch date is invalid or has moved backwards")
    shared_ids = sorted({row["portid"] for row in rows})
    additional_ids = sorted(set(ids) - set(shared_ids))
    if kind == "chokepoints" and additional_ids:
        raise ValueError("Shared PortWatch facts are missing monitored chokepoints")
    shared_windows = {(portwatch_history.ARCHIVE_START, end): shared_ids}
    additional_windows = portwatch_history.collection_windows(kind, additional_ids, end, now)
    regional = source.download_port_windows(additional_windows) if additional_windows else []
    if additional_ids and not any(row["date"] == end for row in regional):
        raise ValueError("PortWatch returned no regional observations for the latest day")

    collected = rows + regional
    for row in collected:
        if any(row.get(metric) is not None and row[metric] < 0 for metric in metrics):
            raise ValueError(f"Negative PortWatch observation: {row['portid']} {row['date']}")
    storage.save_portwatch(kind, collected, service + "/query")
    for window, nodes in additional_windows.items():
        shared_windows.setdefault(window, []).extend(nodes)
    coverage = portwatch_history.record_coverage(kind, ids, end, shared_windows, now)
    summary = {"latest_day": end.isoformat(), "shared_rows": len(rows),
               "regional_rows": len(regional), "history": coverage}
    if kind == "ports":
        try:
            with request_budget(20):
                values = portwatch.port_risk_capacity(tuple(ids))
            storage.set_meta("port_risk_capacity_snapshot", {
                "port_ids": ids, "values": values, "updated_at": now.isoformat(),
            })
        except Exception as exc:
            summary["risk_error"] = f"{type(exc).__name__}: {exc}"
    with storage.connect() as con:
        con.execute("INSERT INTO collection_runs VALUES (?,?,?,?,?,?,?)", (
            uuid.uuid4().hex, "PortWatch", now, now, "ok", len(collected),
            storage.encode({"sources": {kind: summary}}),
        ))
    return summary
