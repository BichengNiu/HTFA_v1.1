"""Public DFM, CBUAE and NY Fed daily data; DuckDB precedes workbook writes.

The legacy sheet name is retained for existing consumers. Only the six report
series are collected: EIBOR overnight/one year, EFFR, CNY/AED, DFM and ADX.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

from openpyxl import load_workbook

from .workbook_sheet_writer import update_indicator_columns as _update_columns
from . import db
from ._official_download import download_file
from .paths import DATA_DIR

RAW_DIR = DATA_DIR / "raw" / "public_market"
TABLE = "public_market_daily"
SHEET = "日度_Wind"
BASE = "https://www.centralbank.ae"
EIBOR_URL = BASE + "/umbraco/surface/eibor/GetEiborData"
FX_PAGE = BASE + "/en/forex-eibor/exchange-rates/"
DFM_PAGE = "https://www.dfm.ae/the-exchange/statistics-reports/historical-data/dfmgi"
ADX_PAGE = "https://www.adx.ae/"
ADX_URL = "https://apigateway.adx.ae/adx/marketwatch/1.1/indexChart/FADGI/5Y"
EFFR_BASE = "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json"
EIBOR_ON = "阿联酋:银行间同业拆借利率(EIBOR):隔夜"
EIBOR_YEAR = "阿联酋:银行间同业拆借利率(EIBOR):1年"
EFFR = "美国:有效联邦基金利率(EFFR)"
CNY = "人民币兑阿联酋迪拉姆"
DFM = "阿联酋DFM综合股票指数"
ADX = "阿联酋FTSE ADX综合股票指数"
INDICATORS = {
    EIBOR_ON: ("%", "阿联酋央行"),
    EIBOR_YEAR: ("%", "阿联酋央行"),
    EFFR: ("%", "美联储纽约分行"),
    CNY: ("AED/CNY", "CBUAE VAT reference exchange rates"),
    DFM: ("点", "Dubai Financial Market"),
    ADX: ("点", "Abu Dhabi Securities Exchange"),
}


def _embedded_json(text: str, element_id: str) -> dict:
    match = re.search(
        rf'<script\b[^>]*id=["\']{re.escape(element_id)}["\'][^>]*>(.*?)</script>',
        text, re.S | re.I,
    )
    if match is None:
        raise ValueError(f"Official page is missing {element_id}")
    return json.loads(match.group(1))


def _row(period: date, indicator: str, value: object, url: str) -> dict:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"Invalid public observation: {indicator}, {period}, {value}")
    if period > date.today():
        raise ValueError(f"Future public observation: {period}")
    return {"period": period, "indicator": indicator, "value": number,
            "source_url": url}


def parse_eibor(text: str) -> list[dict]:
    payload = _embedded_json(text, "eibor-chart-data")
    dates = payload["historicalFullDates"]
    result = []
    for key, indicator in (("historicalOnRates", EIBOR_ON),
                           ("historicalOneYear", EIBOR_YEAR)):
        values = payload[key]
        if len(values) != len(dates):
            raise ValueError("EIBOR date/value lengths differ")
        for stamp, value in zip(dates, values):
            if value is not None:
                result.append(_row(datetime.strptime(stamp, "%d %b %Y").date(),
                                   indicator, value, EIBOR_URL))
    return result


def parse_dfm(payload: dict) -> list[dict]:
    records = payload.get("daily_closing")
    if not isinstance(records, list) or not records:
        raise ValueError("DFM has no daily closing observations")
    return [_row(date.fromisoformat(r["d"][:10]), DFM, r["i"], DFM_PAGE)
            for r in records]


def parse_effr(payload: dict) -> list[dict]:
    records = payload.get("refRates")
    if not isinstance(records, list) or not records:
        raise ValueError("NY Fed has no reference rate observations")
    if any(r.get("type") != "EFFR" for r in records):
        raise ValueError("NY Fed returned a different reference rate")
    return [_row(date.fromisoformat(r["effectiveDate"]), EFFR,
                 r["percentRate"], EFFR_BASE) for r in records]


def parse_adx(payload: dict) -> list[dict]:
    """Parse official FADGI closes; duplicate dates count once, conflicts stay NULL."""
    if str(payload.get("resultMessage", "")).lower() != "success":
        raise ValueError("ADX did not return a successful response")
    records = payload.get("response", {}).get("indexChart")
    if not isinstance(records, list) or not records:
        raise ValueError("ADX has no daily closing observations")
    daily = {}
    for record in records:
        if record.get("indexCode") != "FADGI":
            raise ValueError("ADX returned a different index")
        row = _row(date.fromisoformat(record["positionDate"]), ADX,
                   record["closeValue"], ADX_URL)
        daily.setdefault(row["period"], set()).add(row["value"])
    result = [
        {"period": period, "indicator": ADX,
         "value": next(iter(values)) if len(values) == 1 else None,
         "source_url": ADX_URL}
        for period, values in sorted(daily.items())
    ]
    if not any(row["value"] is not None for row in result):
        raise ValueError("ADX has no unambiguous closing observations")
    return result


def _download_adx() -> None:
    """Discover the official public client's gateway configuration, without login."""
    page_path = RAW_DIR / "adx-page.html"
    download_file(ADX_PAGE, page_path, force=True, browser_transport=True)
    page = page_path.read_text(encoding="utf-8")
    match = re.search(r'<script[^>]+src=["\']([^"\']*/_next/static/chunks/pages/_app-[^"\']+\.js)', page)
    if match is None:
        raise ValueError("ADX public client script is missing")
    script_url = urljoin(ADX_PAGE, match.group(1))
    if not script_url.startswith("https://www.adx.ae/_next/"):
        raise ValueError("ADX client script has an unexpected origin")
    script_path = RAW_DIR / "adx-client.js"
    download_file(script_url, script_path, force=True, browser_transport=True)
    script = script_path.read_text(encoding="utf-8")
    gateway = re.search(
        r'let \w+="([a-f0-9-]{36})",\w+="https://apigateway\.adx\.ae"', script,
    )
    if gateway is None:
        raise ValueError("ADX public gateway configuration is missing")
    from curl_cffi import requests

    response = requests.get(
        ADX_URL, impersonate="chrome", timeout=60,
        headers={"adx-Gateway-APIKey": gateway.group(1), "Channel-ID": "OSS WEB",
                 "X-Correlation-ID": "uuid", "Accept": "application/json",
                 "Origin": ADX_PAGE.rstrip("/"), "Referer": ADX_PAGE},
    )
    response.raise_for_status()
    payload = response.json()
    parse_adx(payload)
    (RAW_DIR / "adx.json").write_text(json.dumps(payload), encoding="utf-8")


def _parse_cny_workbook(path: Path, url: str) -> list[dict]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    result = []
    try:
        for sheet in workbook:
            for cells in sheet.values:
                if len(cells) < 3 or cells[1] != "Chinese Yuan":
                    continue
                stamp = cells[0]
                if not isinstance(stamp, (date, datetime)):
                    raise ValueError(f"Invalid FX workbook date: {stamp}")
                result.append(_row(stamp.date() if isinstance(stamp, datetime)
                                   else stamp, CNY, cells[2], url))
    finally:
        workbook.close()
    if not result:
        raise ValueError(f"FX workbook has no onshore Chinese Yuan: {path.name}")
    return result


def parse_cny_daily(text: str, period: date, url: str) -> list[dict]:
    for row in re.findall(r"<tr\b.*?</tr>", text, re.S | re.I):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cells) >= 2 and cells[-2] == "Chinese Yuan":
            return [_row(period, CNY, cells[-1], url)]
    if "Data for this date not available" in text:
        return []
    raise ValueError(f"FX daily response has no onshore Chinese Yuan: {period}")


def _download_eibor():
    path = RAW_DIR / "eibor.html"
    download_file(EIBOR_URL, path, force=True, browser_transport=True)
    return parse_eibor(path.read_text(encoding="utf-8"))


def _download_effr():
    url = f"{EFFR_BASE}?startDate=2023-01-01&endDate={date.today()}"
    path = RAW_DIR / "effr.json"
    download_file(url, path, force=True, browser_transport=True)
    return parse_effr(json.loads(path.read_text(encoding="utf-8")))


def _collect_adx():
    _download_adx()
    return parse_adx(json.loads((RAW_DIR / "adx.json").read_text(encoding="utf-8")))


def _download_dfm():
    download_file(DFM_PAGE, RAW_DIR / "dfm-page.html", force=True, browser_transport=True)
    # Discover the public API base from the official DFM client config.
    dfm_page = (RAW_DIR / "dfm-page.html").read_text(encoding="utf-8")
    match = re.search(r'apiBaseUrl:"(https://[^"\s]+)"', dfm_page)
    if match is None or not match.group(1).startswith("https://api2.dfm.ae/"):
        raise ValueError("DFM official API base is missing or unexpected")
    from curl_cffi import requests

    response = requests.post(
        match.group(1) + "/data", impersonate="chrome", timeout=60,
        data={"Command": "SearchDFMIndex", "Period": "custom",
              "FromDate": "2023-01-01", "ToDate": str(date.today()),
              "Language": "en", "type": "json"},
    )
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, str):
        payload = json.loads(payload)
    rows = parse_dfm(payload)
    (RAW_DIR / "dfm.json").write_text(json.dumps(payload), encoding="utf-8")
    return rows


def _download_cny():
    download_file(FX_PAGE, RAW_DIR / "fx-page.html", force=True, browser_transport=True)
    page = (RAW_DIR / "fx-page.html").read_text(encoding="utf-8")
    links = _latest_fx_year_links(page)

    def download_fx(link):
        url = urljoin(BASE, link)
        path = RAW_DIR / Path(link).name
        download_file(url, path, force=True, browser_transport=True)
        return _parse_cny_workbook(path, url)

    with ThreadPoolExecutor(max_workers=5) as pool:
        cny = [row for batch in pool.map(download_fx, links) for row in batch]
    latest = max(row["period"] for row in cny)
    days = [latest + timedelta(days=i)
            for i in range(1, (date.today() - latest).days + 1)]

    def fetch_day(period):
        url = (BASE + "/umbraco/Surface/Exchange/GetExchangeRateAllCurrencyDate"
               f"?dateTime={period}&lang=en")
        path = RAW_DIR / f"fx-{period}.html"
        download_file(url, path, force=True, browser_transport=True)
        return parse_cny_daily(path.read_text(encoding="utf-8"), period, url)

    with ThreadPoolExecutor(max_workers=4) as pool:
        cny.extend(row for batch in pool.map(fetch_day, days) for row in batch)
    (RAW_DIR / "cny.json").write_text(json.dumps(cny, default=str), encoding="utf-8")
    return cny



def _cached_cny():
    rows = json.loads((RAW_DIR / "cny.json").read_text(encoding="utf-8"))
    for row in rows:
        row["period"] = date.fromisoformat(row["period"])
    return rows


def _groups(skip_download):
    if not skip_download:
        return (
            ("eibor", (EIBOR_ON, EIBOR_YEAR), _download_eibor),
            ("effr", (EFFR,), _download_effr),
            ("dfm", (DFM,), _download_dfm),
            ("adx", (ADX,), _collect_adx),
            ("cny", (CNY,), _download_cny),
        )
    return (
        ("eibor", (EIBOR_ON, EIBOR_YEAR), lambda: parse_eibor((RAW_DIR / "eibor.html").read_text(encoding="utf-8"))),
        ("effr", (EFFR,), lambda: parse_effr(json.loads((RAW_DIR / "effr.json").read_text(encoding="utf-8")))),
        ("dfm", (DFM,), lambda: parse_dfm(json.loads((RAW_DIR / "dfm.json").read_text(encoding="utf-8")))),
        ("adx", (ADX,), lambda: parse_adx(json.loads((RAW_DIR / "adx.json").read_text(encoding="utf-8")))),
        ("cny", (CNY,), _cached_cny),
    )


def _latest_fx_year_links(page: str) -> list[str]:
    """Use the latest published FX year, including at a calendar rollover."""
    candidates = {}
    for link in re.findall(r'href=["\']([^"\']+fx_[^"\']+_en\.xlsx)["\']', page, re.I):
        match = re.search(r"fx_[a-z]+(\d{2})_en", link, re.I)
        if match:
            candidates[html.unescape(link)] = 2000 + int(match.group(1))
    if not candidates:
        raise ValueError("CBUAE has no dated FX workbooks")
    latest_year = max(candidates.values())
    return sorted(link for link, year in candidates.items() if year == latest_year)


def update(con, *, force: bool = False, skip_download: bool = False) -> dict:
    """Refresh independent official groups; never reuse a failed online fetch."""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    con.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (period DATE, "
                "indicator VARCHAR, value DOUBLE, source_url VARCHAR, "
                "PRIMARY KEY(period, indicator))")
    existing = dict(con.execute(f"SELECT indicator,max(period) FROM {TABLE} "
                                "WHERE value IS NOT NULL GROUP BY 1").fetchall())
    rows = []
    source_results = {}
    for group, indicators, collect in _groups(skip_download):
        try:
            batch = collect()
            keys = [(r["period"], r["indicator"]) for r in batch]
            if len(keys) != len(set(keys)) or {r["indicator"] for r in batch} != set(indicators):
                raise ValueError("Public market group has missing indicators or duplicate keys")
            periods = {}
            for name in indicators:
                dates = [r["period"] for r in batch if r["indicator"] == name and r["value"] is not None]
                if not dates or (name in existing and max(dates) < existing[name]):
                    raise ValueError(f"Public market source coverage regressed: {name}")
                periods[name] = str(max(dates))
            rows.extend(batch)
            source_results[group] = {"status": "ok", "rows": len(batch), "latest_periods": periods}
        except Exception as exc:
            # A rejected group never contributes stale cache or replaces old observations.
            source_results[group] = {"status": "error", "rows": 0,
                                     "error": f"{type(exc).__name__}: {exc}"}
    failed = [name for name, result in source_results.items() if result["status"] == "error"]
    if not rows:
        raise RuntimeError(f"All public market groups failed: {json.dumps(source_results, ensure_ascii=False)}")
    with db.transaction(con):
        con.executemany(f"INSERT OR REPLACE INTO {TABLE} VALUES (?,?,?,?)",
                        [(r["period"], r["indicator"], r["value"], r["source_url"]) for r in rows])
        successful = {r["indicator"] for r in rows}
        db.upsert_dictionary_rows(con, [
            {"indicator_name": name, "frequency": "日", "unit": unit,
             "source": source, "type": "市场", "industry": "金融",
             "updated_at": date.today()} for name, (unit, source) in INDICATORS.items()
            if name in successful
        ])
    return {"status": "partial" if failed else "ok", "rows": len(rows),
            "note": f"公开市场指标成功 {len(successful)}/6；失败组：{', '.join(failed) or '无'}",
            "source_results": source_results,
            "source_periods": {name: result.get("latest_periods", {})
                               for name, result in source_results.items()}}


def merge(workbook_path: Path) -> dict:
    """Update matched columns from DuckDB, preserving all other workbook data."""
    with db.connect(read_only=True) as con:
        observations = con.execute(f"SELECT period,indicator,value FROM {TABLE} ORDER BY period").fetchall()
    if not observations:
        raise ValueError("Public market table is empty")
    path = Path(workbook_path)
    if (path.parent / f"~${path.name}").exists():
        raise RuntimeError("请先关闭 Excel 工作簿")
    workbook = load_workbook(path, keep_links=True)
    temporary = None
    try:
        sheet = workbook[SHEET]
        if ADX not in {sheet.cell(2, i).value for i in range(2, sheet.max_column + 1)}:
            sheet.cell(2, sheet.max_column + 1, ADX)
        _update_columns(sheet, observations, INDICATORS, "日")
        backup_dir = DATA_DIR / "backups"
        backup_dir.mkdir(exist_ok=True)
        shutil.copy2(path, backup_dir / f"public_market_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
        fd, name = tempfile.mkstemp(prefix=".public-market-", suffix=".tmp.xlsx", dir=path.parent)
        os.close(fd)
        temporary = Path(name)
        workbook.save(temporary)
        os.replace(temporary, path)
    finally:
        workbook.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"status": "ok", "rows": len(observations),
            "note": "Wind 表名保留兼容；六个报告在用日度公开源已更新"}
