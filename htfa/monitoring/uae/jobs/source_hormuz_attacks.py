"""Maintain the evidence register for confirmed vessel attacks in Hormuz.

The optional local ``raw/hormuz_attacks/reviewed.csv`` adds vetted news and
advisory evidence through ``event_date,vessel,imo,scope,source_url``. A reviewed
zero uses the first day of the covered month, blank vessel and IMO fields,
and scope ``已核查无遇袭``. Reviewed evidence persists in DuckDB across refreshes.
"""

from __future__ import annotations

import csv
import re
from datetime import date, datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit

import requests

from htfa.monitoring.uae.contracts.oil.hormuz_attacks import (
    HORMUZ_ATTACKS_LABEL,
    HORMUZ_ATTACKS_SHEET,
    HORMUZ_ATTACKS_SOURCE,
    HORMUZ_ATTACKS_UNIT,
)

from . import db
from .paths import RAW_DIR
from .workbook_sheet_writer import merge_source_sheet

IMO_URL = "https://www.imo.org/en/mediacentre/hottopics/pages/middle-east-highlighted-incidents.aspx"
REVIEW_PATH = RAW_DIR / "hormuz_attacks" / "reviewed.csv"
FIRST_MONTH = date(2026, 3, 1)
GULF_TIME = timezone(timedelta(hours=4))
MONTHS = "January February March April May June July August September October November December".split()


def _html_text(value: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", value)).split())


def _name_key(name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", name.upper())


def parse_imo(html: str) -> list[tuple]:
    """Read only named ships with a confirmed direct attack in the Strait."""
    result = []
    tables = re.findall(r"<table\b[^>]*>(.*?)</table>", html, re.I | re.S)
    incident_tables = [table for table in tables if "ship name" in _html_text(table).lower()]
    if len(incident_tables) != 1:
        raise ValueError("IMO 已确认事件表缺失或格式发生变化")
    published = re.search(r"as at (\d{1,2}) (\w+) (\d{4})", _html_text(html), re.I)
    if published is None:
        raise ValueError("IMO 事件表缺少发布日期")
    month = MONTHS.index(published[2].title()) + 1
    year = int(published[3])
    previous_month = month
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", incident_tables[0], re.I | re.S):
        cells = [
            _html_text(cell)
            for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.I | re.S)
        ]
        if not cells or cells[0].casefold() == "date":
            continue
        if len(cells) != 4:
            raise ValueError("IMO 事件表出现非预期列数")
        reported_date, ship, location, summary = cells
        day_text, month_text = reported_date.split()[:2]
        event_month = MONTHS.index(month_text.title()) + 1
        if event_month > previous_month + 6:
            year -= 1
        previous_month = event_month
        if not re.fullmatch(r"Strait of Hormuz(?:\s*[-–]\s*Oman TTW)?", location, re.I):
            continue
        if re.search(r"\b(?:near miss|suspicious activity)\b", summary, re.I):
            continue
        confirmed = re.sub(r"\bno (?:damage|injuries|fatalities)\b", "", summary, flags=re.I)
        if not re.search(r"\b(damaged|damage|sunk|injur\w*|fatalit\w*|struck|attack\w*)\b", confirmed, re.I):
            continue
        match = re.search(r"\s*\((?:IMO\s*)?(\d+)\)\s*$", ship, re.I)
        imo = match[1] if match and len(match[1]) == 7 else None
        name = ship[:match.start()].strip() if match else ship
        if not _name_key(name) or name.casefold() in {"withheld", "name withheld", "unknown"}:
            continue
        result.append((date(year, event_month, int(day_text)), name, imo, location, IMO_URL))
    if not result:
        raise ValueError("IMO 已确认事件表没有可识别的海峡遇袭记录")
    return result


def _reviewed_rows(path: Path) -> tuple[list[tuple], list[tuple[date, str]]]:
    if not path.exists():
        return [], []
    result = []
    zero_months = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            event_day = date.fromisoformat(row["event_date"])
            name = row["vessel"].strip()
            imo = row["imo"].strip() or None
            location = row["scope"].strip()
            source = row["source_url"].strip()
            url = urlsplit(source)
            if url.scheme != "https" or not url.hostname:
                raise ValueError(f"船舶遇袭复核记录缺少有效来源：{event_day}")
            if location == "已核查无遇袭" and event_day.day == 1 and not name and not imo:
                zero_months.append((event_day, source))
                continue
            if (not _name_key(name) or (imo and not re.fullmatch(r"\d{7}", imo))
                    or location not in {"海峡内", "进出航道"}):
                raise ValueError(f"船舶遇袭复核记录无效：{event_day} {name}")
            result.append((event_day, name, imo, location, source))
    return result, zero_months


def update(con, *, force: bool = False, skip_download: bool = False) -> dict:
    """Upsert public evidence and rebuild counts from the incident register."""
    reviewed, zero_months = _reviewed_rows(REVIEW_PATH)
    downloaded = []
    if not skip_download:
        response = requests.get(IMO_URL, timeout=30)
        response.raise_for_status()
        downloaded = parse_imo(response.text)
    today = datetime.now(GULF_TIME).date()
    candidates = [row for row in [*downloaded, *reviewed] if FIRST_MONTH <= row[0] <= today]
    with db.transaction(con):
        con.execute("CREATE SCHEMA IF NOT EXISTS detail")
        con.execute("""
            CREATE TABLE IF NOT EXISTS detail.hormuz_vessel_attacks (
                event_date DATE, vessel_key VARCHAR, vessel_name VARCHAR, imo VARCHAR,
                scope VARCHAR, source_url VARCHAR,
                PRIMARY KEY (event_date, vessel_key, source_url)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS detail.hormuz_reviewed_zero_months (
                month_start DATE PRIMARY KEY, source_url VARCHAR
            )
        """)
        closed_zero_months = [row for row in zero_months if FIRST_MONTH <= row[0] < today.replace(day=1)]
        if closed_zero_months:
            con.executemany(
                "INSERT OR REPLACE INTO detail.hormuz_reviewed_zero_months VALUES (?, ?)",
                closed_zero_months,
            )
        if candidates:
            con.executemany(
                "INSERT OR REPLACE INTO detail.hormuz_vessel_attacks VALUES (?, ?, ?, ?, ?, ?)",
                [(day, _name_key(name), name, imo, scope, source)
                 for day, name, imo, scope, source in candidates],
            )
        con.execute("""
            CREATE OR REPLACE TABLE hormuz_attacks_monthly AS
            WITH aliases AS (
                SELECT vessel_key, min(imo) AS imo
                FROM detail.hormuz_vessel_attacks WHERE imo IS NOT NULL
                GROUP BY vessel_key HAVING count(DISTINCT imo) = 1
            ), counts AS (
                SELECT last_day(event_date) AS period,
                       count(DISTINCT coalesce('imo:' || incidents.imo, 'imo:' || aliases.imo,
                                               'name:' || vessel_key)) AS value
                FROM detail.hormuz_vessel_attacks AS incidents
                LEFT JOIN aliases USING (vessel_key)
                GROUP BY period
            )
            SELECT last_day(months.month_start) AS period, ? AS indicator,
                   coalesce(counts.value, CASE WHEN reviewed.month_start IS NOT NULL THEN 0 END) AS value
            FROM generate_series(?::DATE, ?::DATE, INTERVAL '1 month') AS months(month_start)
            LEFT JOIN counts ON counts.period = last_day(months.month_start)
            LEFT JOIN detail.hormuz_reviewed_zero_months AS reviewed
                ON reviewed.month_start = months.month_start
            WHERE last_day(months.month_start) < ?::DATE
            ORDER BY period
        """, [HORMUZ_ATTACKS_LABEL, FIRST_MONTH, today, today.replace(day=1)])
        count = con.execute("SELECT count(value) FROM hormuz_attacks_monthly").fetchone()[0]
        if not count:
            raise ValueError("没有可发布的霍尔木兹海峡完整月份")
        db.upsert_dictionary_rows(con, [{
            "indicator_name": HORMUZ_ATTACKS_LABEL, "frequency": "月",
            "unit": HORMUZ_ATTACKS_UNIT, "source": HORMUZ_ATTACKS_SOURCE,
            "type": "数量", "industry": "地缘安全", "updated_at": today,
        }])
    return {"status": "ok", "rows": count, "note": f"{len(candidates)} 条公开来源记录"}


def merge(workbook_path: Path) -> dict:
    """Build the monthly sheet from the persisted DuckDB indicator."""
    def spec(con):
        rows = con.execute("SELECT period, value FROM hormuz_attacks_monthly").fetchall()
        return {
            "name": HORMUZ_ATTACKS_SHEET, "title": HORMUZ_ATTACKS_LABEL,
            "indicators": [HORMUZ_ATTACKS_LABEL],
            "rows": [(period, {HORMUZ_ATTACKS_LABEL: value}) for period, value in rows],
        }

    return merge_source_sheet(workbook_path, spec)
