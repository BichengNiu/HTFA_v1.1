"""Regression coverage for December source freshness and transport fixes."""
from datetime import date
from io import BytesIO
import json

import duckdb
import pytest
from openpyxl import Workbook

from htfa.monitoring.uae.jobs import download_t100, fetch_wam, source_oil_dubai_wb as wb
from htfa.monitoring.uae.jobs.publish_report import indicator_periods


def test_bts_restarts_form_with_fresh_session(monkeypatch, tmp_path):
    opened = []
    class Session:
        def __init__(self, **kwargs):
            opened.append(self)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    def download(session, year, directory):
        if len(opened) < 3:
            raise download_t100.requests.exceptions.ConnectionError("reset")
        return 7
    monkeypatch.setattr(download_t100.requests, "Session", Session)
    monkeypatch.setattr(download_t100, "download_year", download)
    monkeypatch.setattr(download_t100.time, "sleep", lambda _: None)
    assert download_t100.download_year_with_retry(2026, tmp_path) == 7
    assert len(opened) == 3


def test_pink_sheet_exact_code_unit_and_month(monkeypatch):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Monthly Prices"
    sheet.append(["Month", "Crude oil, Brent", "Crude oil, Dubai"])
    sheet.append([None, "($/bbl)", "($/bbl)"])
    sheet.append([None, "CRUDE_BRENT", "CRUDE_DUBAI"])
    sheet.append(["2026M10", 125.0, 102.7])
    sheet.append(["2026/11", 95.3, 90.2])
    sheet.append(["2026M12", 99.0, 99.0])
    payload = BytesIO()
    workbook.save(payload)
    assert wb.parse_workbook(payload.getvalue(), today=date(2026, 12, 10)) == [
        (date(2026, 10, 31), 102.7), (date(2026, 11, 30), 90.2)]
    official = "https://thedocs.worldbank.org/en/doc/x/related/CMO-Historical-Data-Monthly.xlsx"
    assert wb.discover_monthly_url(f'<a href="{official}">Monthly prices</a>') == official
    with pytest.raises(ValueError):
        wb.discover_monthly_url('<a href="https://example.com/CMO-Historical-Data-Monthly.xlsx">fake</a>')


def test_wam_empty_sitemap_does_not_extend_series(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch_wam, "RAW_DIR", tmp_path)
    url = "https://www.wam.ae/sitemap/news/en/2026/11/english.xml"
    monkeypatch.setattr(fetch_wam, "_sitemap_month_urls", lambda *args: [url])
    monkeypatch.setattr(fetch_wam, "_fetch", lambda _: (
        200, "application/xml", b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>'))
    with pytest.raises(RuntimeError, match="publication coverage is incomplete"):
        fetch_wam.discover_auto_articles(start=date(2026, 11, 1), end=date(2026, 11, 30))


def test_observation_periods_use_non_null_values():
    with duckdb.connect() as con:
        con.execute("CREATE SCHEMA report")
        con.execute("CREATE TABLE report.sheets (sheet_index INT,sheet_name VARCHAR,heading VARCHAR,column_count INT)")
        con.execute("CREATE TABLE report.observations (sheet_index INT,column_index INT,period TIMESTAMP,value DOUBLE)")
        con.execute("INSERT INTO report.sheets VALUES (1,'test',?,4)", [json.dumps([["title",None,None,None],["指标名称","A","B","C"]])])
        con.execute("INSERT INTO report.observations VALUES (1,1,'2026-10-31',0),(1,1,'2026-11-30',NULL),(1,2,'2026-11-30',3)")
        rows = indicator_periods(con)
        assert [row["latest_published_period"] for row in rows] == ["2026-10-31", "2026-11-30", None]
        assert [row["observations"] for row in rows] == [1,1,0]


def test_source_attempts_preserve_previous_success_on_failed_retry(tmp_path):
    from datetime import datetime, timezone, timedelta
    from htfa.monitoring.uae.jobs import daily_refresh, db
    path = tmp_path / "audit.duckdb"
    with db.connect(path) as con:
        db.init_schema(con)
    earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
    daily_refresh.record_source_attempt(path, "oil_opec", {"status": "ok", "update": {"latest_source_period": "2026-10"}}, earlier, "windows")
    daily_refresh.record_source_attempt(path, "oil_opec", {"status": "error", "error": "sensitive raw error"}, datetime.now(timezone.utc), "cloud")
    with db.connect(path, read_only=True) as con:
        result = daily_refresh.source_attempts(con)["oil_opec"]
    assert result["status"] == "error"
    assert result["scope"] == "cloud"
    assert result["last_success_at"]
    assert result["period_evidence"]["latest_source_period"] is None
