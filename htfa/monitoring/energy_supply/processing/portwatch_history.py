"""Verify archived PortWatch coverage against the collector's validated windows.

Only verified empty upstream results may remain missing; never manufacture zeros.
"""
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import htfa.monitoring.energy_supply.data.storage as data_store
from htfa.monitoring.energy_supply.data import queries
from htfa.monitoring.energy_supply.processing import catalogs

AUDIT_PREFIX = "portwatch_history_coverage:"
SOURCE_GAP_TTL = timedelta(days=7)
MAX_CHUNK_DAYS = 90
ARCHIVE_START = date(2019, 1, 1)


def _dates(first, last):
    for offset in range((last - first).days + 1):
        yield first + timedelta(days=offset)


def _intervals(days):
    first = previous = None
    for day in sorted(days):
        if previous is not None and day != previous + timedelta(days=1):
            yield first, previous
            first = None
        if first is None:
            first = day
        previous = day
    if first is not None:
        yield first, previous


def _ids(kind):
    return tuple(sorted(str(row["portid"]) for row in catalogs.load_catalog(kind)
                        if kind == "chokepoints" or row.get("statistics_available", bool(
                            re.fullmatch(r"(?:port|fso)\d+", str(row.get("portid", "")))))))


def _state(kind, ids=None, end=None):
    ids = _ids(kind) if ids is None else tuple(sorted(set(ids)))
    audit = data_store.meta(AUDIT_PREFIX + kind, {})
    earliest, latest = queries.portwatch_date_bounds(kind)
    if end is None:
        end = max(filter(None, (latest, date.fromisoformat(audit["last_day"])
                                if audit.get("last_day") else None)), default=None)
    if not ids or end is None:
        raise ValueError(f"{kind} 缺少历史范围或统计节点")
    first = min(filter(None, (earliest, ARCHIVE_START,
                              date.fromisoformat(audit["first_day"])
                              if audit.get("first_day") else None)))
    stored = queries.portwatch_keys(kind, ids, first, end)
    expected = {(node, day) for node in ids for day in _dates(first, end)}
    return {"kind": kind, "ids": ids, "first": first, "last": end,
            "expected": expected, "missing": expected - stored, "audit": audit}


def _verified_missing(audit, now):
    verified = {}
    for gap in audit.get("source_missing", []):
        checked = datetime.fromisoformat(gap["verified_at"])
        if timedelta(0) <= now - checked < SOURCE_GAP_TTL:
            for day in _dates(date.fromisoformat(gap["first"]), date.fromisoformat(gap["last"])):
                verified[gap["node_id"], day] = checked
    return verified


def _report(state, verified):
    missing = state["missing"]
    unverified = missing - verified.keys()
    return {"first_day": state["first"].isoformat(), "last_day": state["last"].isoformat(),
            "nodes": len(state["ids"]), "expected_records": len(state["expected"]),
            "stored_records": len(state["expected"]) - len(missing),
            "source_missing_records": len(missing) - len(unverified),
            "unverified_missing_records": len(unverified),
            "status": "unverified_gaps" if unverified else "source_gaps" if missing else "complete"}


def needs_repair(now=None, kind=None):
    now = now or datetime.now(timezone.utc)
    for kind in ((kind,) if kind is not None else ("ports", "chokepoints")):
        try:
            state = _state(kind)
        except ValueError:
            return True
        if not state["audit"] or state["missing"] - _verified_missing(state["audit"], now).keys():
            return True
    return False


def collection_windows(kind, ids, end, now):
    """Request unresolved historic gaps and a two-week overlap for revisions."""
    if not ids:
        return {}
    state = _state(kind, ids, end)
    verified = _verified_missing(state["audit"], now)
    recent = max(state["first"], end - timedelta(days=13))
    windows = {(recent, end): sorted(ids)}
    by_node = defaultdict(set)
    for node, day in state["missing"] - verified.keys():
        if day < recent:
            by_node[node].add(day)
    for node, days in sorted(by_node.items()):
        for first, last in _intervals(days):
            while first <= last:
                stop = min(last, first + timedelta(days=MAX_CHUNK_DAYS - 1))
                windows.setdefault((first, stop), []).append(node)
                first = stop + timedelta(days=1)
    return windows


def record_coverage(kind, ids, end, windows, now):
    """Certify only absent keys covered by a complete, verified source query."""
    state = _state(kind, ids, end)
    verified = _verified_missing(state["audit"], now)
    by_node = defaultdict(list)
    for (first, last), nodes in windows.items():
        for node in nodes:
            by_node[node].append((first, last))
    remaining = defaultdict(set)
    for node, day in state["missing"]:
        if any(first <= day <= last for first, last in by_node[node]):
            verified[node, day] = now
        if (node, day) in verified:
            remaining[node, verified[node, day]].add(day)
    report = _report(state, verified)
    if report["unverified_missing_records"]:
        raise ValueError(f"{kind}: {report['unverified_missing_records']} unverified historical gaps")
    gaps = [{"node_id": node, "first": first.isoformat(), "last": last.isoformat(),
             "verified_at": checked.isoformat()}
            for (node, checked), days in sorted(remaining.items())
            for first, last in _intervals(days)]
    report.update({"node_ids": list(state["ids"]), "checked_at": now.isoformat(),
                   "source_missing": gaps})
    data_store.set_meta(AUDIT_PREFIX + kind, report)
    return report


def validate_kind(kind, now=None):
    now = now or datetime.now(timezone.utc)
    state = _state(kind)
    report = _report(state, _verified_missing(state['audit'], now))
    if not state['audit'] or report['unverified_missing_records']:
        raise ValueError(f"{kind} 历史完整性校验失败：未校验缺口 {report['unverified_missing_records']} 条")
    return report


def validate_all(now=None):
    now = now or datetime.now(timezone.utc)
    reports = {}
    for kind in ("ports", "chokepoints"):
        reports[kind] = validate_kind(kind, now)
    return reports
