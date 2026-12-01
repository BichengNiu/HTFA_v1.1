"""Tests for the public OPEC/EIA oil-data source."""

from __future__ import annotations

import json
from datetime import date
from io import BytesIO
from urllib.error import HTTPError

import pandas as pd
import pytest
from openpyxl import load_workbook

from htfa.monitoring.uae.jobs import db, source_oil, source_oil_brent, source_oil_opec, publish_report
from htfa.monitoring.uae.jobs.source_registry import resolve_source_names
from htfa.monitoring.uae.data.database import published_source
from htfa.monitoring.uae.processing.oil.data import load_oil_market_data


def test_brent_can_publish_without_opec(tmp_path, monkeypatch):
    assert resolve_source_names("oil,oil_brent") == ["oil_brent", "oil_dubai", "oil_opec"]
    price_path = tmp_path / "brent.xlsx"
    monkeypatch.setattr(source_oil, "PRICE_RAW_PATH", price_path)

    def download(url, destination, **kwargs):
        if url == source_oil.OPEC_MOMR_HOME_URL:
            raise HTTPError(url, 403, "forbidden", None, None)
        assert url == source_oil.EIA_BRENT_XLS_URL
        destination.write_bytes(_price_payload())
        return "downloaded"

    def download_api():
        source_oil._brent_api_raw_path().write_text(json.dumps({"response": {
            "frequency": "daily", "total": 1, "data": [
                {"period": "2026-01-02", "series": "RBRTE", "value": 70.5, "units": "$/BBL"},
            ],
        }}), encoding="utf-8")
        return "downloaded/API"

    monkeypatch.setattr(source_oil, "download_file", download)
    monkeypatch.setattr(source_oil, "_download_brent_api", download_api)
    database = tmp_path / "test.duckdb"
    workbook = tmp_path / "test.xlsx"
    monkeypatch.setattr(db, "DB_PATH", database)
    pd.DataFrame({"untouched": [1]}).to_excel(workbook, sheet_name="existing", index=False)
    with db.connect(database) as con:
        db.init_schema(con)
        with pytest.raises(HTTPError, match="403"):
            source_oil_opec.update(con)
        assert source_oil_brent.update(con)["rows"] == 2
        assert con.execute("SELECT max(period) FROM eia_brent_spot_daily").fetchone()[0] == date(2026, 1, 5)

    assert source_oil_brent.merge(workbook)["rows"] == 2
    book = load_workbook(workbook, read_only=True)
    try:
        assert book.sheetnames == ["existing", source_oil.PRICE_SHEET]
    finally:
        book.close()


def _price_payload() -> bytes:
    content = BytesIO()
    frame = pd.DataFrame(
        [
            ["Sourcekey", "RBRTE"],
            ["Date", "Europe Brent Spot Price FOB (Dollars per Barrel)"],
            [pd.Timestamp("2026-01-02"), 70.5],
            [pd.Timestamp("2026-01-05"), 71.25],
        ]
    )
    with pd.ExcelWriter(content, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="Data 1", index=False, header=False)
    return content.getvalue()


def _opec_payload() -> bytes:
    return b"""
    <html><h4>Table 5 - 7</h4>
    <table>
      <tr><td>Secondary sources</td><td>Dec 25</td><td>Jan 26</td><td>Jun 26</td><td>Jul 26</td><td>Aug 26</td></tr>
      <tr><td>UAE</td><td>3200</td><td>3210</td><td>3810</td><td>3780</td><td>3835</td></tr>
    </table></html>
    """


def _dubai_payload() -> bytes:
    return b"""<?xml version='1.0' encoding='UTF-8'?>
<message:StructureSpecificData xmlns:message='http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message'
    xmlns:ss='http://www.sdmx.org/resources/sdmxml/schemas/v2_1/data/structurespecific'>
  <message:DataSet>
    <message:Series>
      <message:Obs TIME_PERIOD='2026-M01' OBS_VALUE='62.72818181818182'/>
      <message:Obs TIME_PERIOD='2026-M02' OBS_VALUE='68.5085'/>
      <message:Obs TIME_PERIOD='2026-M03' OBS_VALUE='.'/>
    </message:Series>
  </message:DataSet>
</message:StructureSpecificData>
"""


def test_parse_opec_and_eia_payloads_normalize_units() -> None:
    production = source_oil.parse_opec_latest_production(_opec_payload())
    prices = source_oil.parse_brent_xls(_price_payload())
    dubai_prices = source_oil.parse_imf_dubai_xml(_dubai_payload())

    assert [(item.period, item.production_bpd) for item in production] == [
        (pd.Timestamp("2025-12-31").date(), 3_200_000.0),
        (pd.Timestamp("2026-01-31").date(), 3_210_000.0),
        (pd.Timestamp("2026-06-30").date(), 3_810_000.0),
        (pd.Timestamp("2026-07-31").date(), 3_780_000.0),
        (pd.Timestamp("2026-08-31").date(), 3_835_000.0),
    ]
    assert [(item.period, item.price_usd_bbl) for item in prices] == [
        (pd.Timestamp("2026-01-02").date(), 70.5),
        (pd.Timestamp("2026-01-05").date(), 71.25),
    ]
    assert [(item.period, item.price_usd_bbl) for item in dubai_prices] == [
        (pd.Timestamp("2026-01-31").date(), 62.72818181818182),
        (pd.Timestamp("2026-02-28").date(), 68.5085),
    ]


def test_opec_archive_supports_legacy_table_number_and_newest_revision(tmp_path) -> None:
    latest_path = tmp_path / "momr_supply_161.html"
    archive_path = tmp_path / "momr_supply_160.html"
    latest_path.write_bytes(_opec_payload())
    archive_path.write_bytes(
        _opec_payload()
        .replace(b"Table 5 - 7", b"Table 5 - 8")
        .replace(b"3835", b"3800")
    )

    observations = source_oil.parse_opec_production_reports(
        [latest_path, archive_path]
    )

    august = next(item for item in observations if item.source_period == "2026-08")
    assert august.production_bpd == 3_835_000.0
    assert august.source_file == latest_path.name


def test_update_merge_and_oil_loader_use_duckdb_as_source_of_truth(tmp_path, monkeypatch) -> None:
    price_path = tmp_path / "brent_spot_daily.xls"
    dubai_path = tmp_path / "imf_dubai_crude_monthly.xml"
    database_path = tmp_path / "uae.duckdb"
    monkeypatch.setattr(source_oil, "PRICE_RAW_PATH", price_path)
    monkeypatch.setattr(source_oil, "DUBAI_RAW_PATH", dubai_path)
    opec_path = tmp_path / "momr_world_oil_supply.html"
    home_path = tmp_path / "momr_home.html"
    monkeypatch.setattr(source_oil, "OPEC_RAW_PATH", opec_path)
    monkeypatch.setattr(source_oil, "OPEC_HOME_RAW_PATH", home_path)
    monkeypatch.setattr(source_oil, "RAW_DIR", tmp_path)
    monkeypatch.setattr(source_oil.db, "DB_PATH", database_path)

    def fake_download(url, destination, **kwargs):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(
            _price_payload()
            if destination == price_path
            else _dubai_payload()
            if destination == dubai_path
            else b'<a href="/momr/chapter/1/2">World oil supply</a>'
            if destination == home_path
            else _opec_payload()
        )
        return "downloaded"

    monkeypatch.setattr(source_oil, "download_file", fake_download)
    api_rows = [
        {
            "period": item.period.isoformat(),
            "series": "RBRTE",
            "value": item.price_usd_bbl,
            "units": "$/BBL",
        }
        for item in source_oil.parse_brent_xls(_price_payload())
    ]
    monkeypatch.setattr(
        source_oil,
        "fetch_bytes",
        lambda url: json.dumps({
            "response": {"frequency": "daily", "total": len(api_rows), "data": api_rows}
        }).encode(),
    )
    con = db.connect(database_path)
    db.init_schema(con)
    try:
        outcome = source_oil.update(con, force=True)
    finally:
        con.close()

    assert outcome["status"] == "ok"
    read_con = db.connect(database_path, read_only=True)
    try:
        assert read_con.execute(
            f"SELECT period, production_bpd FROM {source_oil.OPEC_PRODUCTION_TABLE} ORDER BY period"
        ).fetchall() == [
            (pd.Timestamp("2025-12-31").date(), 3_200_000.0),
            (pd.Timestamp("2026-01-31").date(), 3_210_000.0),
            (pd.Timestamp("2026-06-30").date(), 3_810_000.0),
            (pd.Timestamp("2026-07-31").date(), 3_780_000.0),
            (pd.Timestamp("2026-08-31").date(), 3_835_000.0),
        ]
        assert read_con.execute(
            f"SELECT count(*) FROM {source_oil.EIA_PRICE_TABLE}"
        ).fetchone()[0] == 2
        assert read_con.execute(
            f"SELECT period, price_usd_bbl FROM {source_oil.DUBAI_PRICE_TABLE}"
        ).fetchall() == [
            (pd.Timestamp("2026-01-31").date(), 62.72818181818182),
            (pd.Timestamp("2026-02-28").date(), 68.5085),
        ]
    finally:
        read_con.close()

    workbook_path = tmp_path / "阿联酋.xlsx"
    with pd.ExcelWriter(workbook_path, engine="openpyxl") as writer:
        names = ["阿联酋石油活跃钻机数", source_oil.PRODUCTION_INDICATOR,
                 source_oil.PRICE_INDICATOR, source_oil.DUBAI_PRICE_INDICATOR]
        pd.DataFrame({"指标名称": names, "类型": ["指标"] * 4, "行业": ["能源"] * 4,
                      "数据来源": ["测试官方"] * 4, "预测变量": ["否"] * 4}).to_excel(
            writer, sheet_name="指标字典", index=False
        )
        # The oil page also requires the independently maintained rig series.
        rig_sheet = writer.book.create_sheet("月度_贝克休斯")
        for row in (
            ["Baker Hughes", None],
            ["指标名称", "阿联酋石油活跃钻机数"],
            ["频率", "月"],
            ["单位", "台"],
            ["来源", "Baker Hughes"],
            ["更新时间", pd.Timestamp("2026-01-31")],
            [pd.Timestamp("2026-01-31"), 60],
        ):
            rig_sheet.append(row)
    merge_result = source_oil.merge(workbook_path)

    assert merge_result["status"] == "ok"
    with db.connect(database_path) as con:
        publish_report.publish_workbook(con, workbook_path)
    with monkeypatch.context() as no_excel:
        no_excel.setattr(pd, "ExcelFile", lambda *args, **kwargs: pytest.fail("Excel I/O forbidden"))
        data = load_oil_market_data(published_source(database_path))
    assert data.prices.columns.tolist() == ["布伦特现货", "迪拜现货"]
    assert data.production.iloc[-1] == 3_835_000.0
    assert data.metadata["布伦特现货"].source == "U.S. EIA"
    assert data.metadata["迪拜现货"].source == (
        "IMF Primary Commodity Price System (PCPS)"
    )
    assert data.metadata["迪拜现货"].unit == "美元/桶"
    assert data.metadata["阿联酋原油产量"].source == "OPEC MOMR"

    merged_workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        assert source_oil.DUBAI_PRICE_SHEET in merged_workbook.sheetnames
        dubai_sheet = merged_workbook[source_oil.DUBAI_PRICE_SHEET]
        assert dubai_sheet.cell(2, 2).value == source_oil.DUBAI_PRICE_INDICATOR
        assert dubai_sheet.cell(7, 1).value == pd.Timestamp("2026-02-28").to_pydatetime()
        assert dubai_sheet.cell(7, 2).value == 68.5085
    finally:
        merged_workbook.close()
