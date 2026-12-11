"""从 OPEC MOMR/EIA/IMF 抓取阿联酋原油产量与基准油价。

数据链路为：OPEC MOMR + EIA XLS + IMF PCPS API → ``htfa/monitoring/uae/assets/raw/oil/`` →
DuckDB 长表 → ``月度_OPEC``/``日度_EIA``/``月度_Dubai`` 宽表。Excel 只由
``merge()`` 重建，不在抓取阶段直接写入指标数据。
"""

from __future__ import annotations

import calendar
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit

import pandas as pd

from .db import transaction
from . import db
from ._official_download import download_file, fetch_bytes
from .paths import DATA_DIR
from .workbook_sheet_writer import write_indicator_sheets

RAW_DIR = DATA_DIR / "raw" / "oil"
PRICE_RAW_PATH = RAW_DIR / "brent_spot_daily.xls"
DUBAI_RAW_PATH = RAW_DIR / "imf_dubai_crude_monthly.xml"
OPEC_RAW_PATH = RAW_DIR / "momr_world_oil_supply.html"
OPEC_HOME_RAW_PATH = RAW_DIR / "momr_home.html"

EIA_BRENT_XLS_URL = "https://www.eia.gov/dnav/pet/hist_xls/RBRTEd.xls"
EIA_BRENT_API_URL = "https://api.eia.gov/v2/petroleum/pri/spt/data/"
_EIA_PAGE_SIZE = 5000
IMF_DUBAI_API_URL = (
    "https://api.imf.org/external/sdmx/2.1/data/"
    "IMF.RES,PCPS/G001.POILDUB.USD.M?startPeriod=1992-01"
)
OPEC_MOMR_HOME_URL = "https://publications.opec.org/momr"
OPEC_PDF_PAGE = "https://momr.opec.org/pdf-download/"
OPEC_PRODUCTION_TABLE = "opec_crude_production_monthly"
EIA_PRICE_TABLE = "eia_brent_spot_daily"
DUBAI_PRICE_TABLE = "imf_dubai_crude_monthly"

PRODUCTION_SHEET = "月度_OPEC"
PRICE_SHEET = "日度_EIA"
DUBAI_PRICE_SHEET = "月度_Dubai"
PRODUCTION_INDICATOR = "阿联酋原油产量"
PRICE_INDICATOR = "布伦特现货"
DUBAI_PRICE_INDICATOR = "全球: 名义商品价格: 迪拜原油"
PRODUCTION_SOURCE = "OPEC MOMR"
PRICE_SOURCE = "U.S. EIA"
DUBAI_PRICE_SOURCE = "IMF Primary Commodity Price System (PCPS)"

@dataclass(frozen=True)
class ProductionObservation:
    """一条 OPEC MOMR 月度原油产量观测，单位为桶/日。"""

    period: date
    production_bpd: float
    source_period: str
    source_file: str = ""


@dataclass(frozen=True)
class PriceObservation:
    """一条 EIA Brent 日度现货价观测，单位为美元/桶。"""

    period: date
    price_usd_bbl: float


@dataclass(frozen=True)
class DubaiPriceObservation:
    """一条 IMF PCPS 迪拜原油月度均价观测，单位为美元/桶。"""

    period: date
    price_usd_bbl: float


def _positive_number(value: object, *, field: str) -> float:
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 不是数值：{value!r}") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field} 不是非负有限数值：{value!r}")
    return number


def discover_opec_supply_url(payload: bytes | str) -> str:
    """从 OPEC MOMR 首页发现当前报告的 World oil supply 页面。"""

    html = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    candidates: list[str] = []
    for anchor in re.finditer(
        r"<a\b(?P<attrs>[^>]*)>(?P<body>.*?)</a>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        body = " ".join(re.sub(r"<[^>]+>", " ", anchor.group("body")).split())
        if body.casefold() != "world oil supply":
            continue
        href = re.search(
            r"\bhref=[\"'](?P<href>/momr/(?:archive/)?chapter/\d+/\d+)[\"']",
            anchor.group("attrs"),
            flags=re.IGNORECASE,
        )
        if href is not None:
            candidates.append(href.group("href"))
    archive_candidate = next(
        (href for href in candidates if "/archive/chapter/" in href),
        None,
    )
    if archive_candidate is not None:
        return urljoin(OPEC_MOMR_HOME_URL, archive_candidate)
    if candidates:
        return urljoin(OPEC_MOMR_HOME_URL, candidates[0])
    raise ValueError("OPEC MOMR 首页未发现当前 World oil supply 页面")


def discover_opec_archive_links(payload: bytes | str) -> list[tuple[date, str]]:
    """发现 OPEC MOMR 首页列出的历史月报，按发布日期倒序返回。"""

    html = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    month_numbers = {
        name: number
        for number, name in enumerate(
            ("january", "february", "march", "april", "may", "june",
             "july", "august", "september", "october", "november", "december"),
            start=1,
        )
    }
    discovered: dict[str, tuple[date, str]] = {}
    for anchor in re.finditer(
        r"<a\b(?P<attrs>[^>]*)>(?P<body>.*?)</a>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        href = re.search(
            r"\bhref=[\"'](?P<href>/momr/archive/(?P<id>\d+)/?)[\"']",
            anchor.group("attrs"),
            flags=re.IGNORECASE,
        )
        if href is None:
            continue
        body = " ".join(re.sub(r"<[^>]+>", " ", anchor.group("body")).split())
        release = re.search(
            r"(?P<month>January|February|March|April|May|June|July|August|"
            r"September|October|November|December)\s+(?P<year>20\d{2})",
            body,
            flags=re.IGNORECASE,
        )
        if release is None:
            continue
        month = month_numbers[release.group("month").casefold()]
        release_date = date(int(release.group("year")), month, 1)
        report_id = href.group("id")
        discovered[report_id] = (
            release_date,
            urljoin(OPEC_MOMR_HOME_URL, href.group("href")),
        )
    return sorted(discovered.values(), reverse=True)


class _OpecTableParser(HTMLParser):
    """Extract rows from one already-isolated HTML table."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag.lower() == "tr":
            self._row = []
        elif tag.lower() in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"td", "th"} and self._cell is not None and self._row is not None:
            value = " ".join("".join(self._cell).split())
            self._row.append(value)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None


def parse_opec_latest_production(payload: bytes | str) -> list[ProductionObservation]:
    """Parse UAE monthly observations from OPEC MOMR's secondary-source table.

    Each OPEC report publishes its latest available months in ``tb/d``.
    Historical reports are parsed with the same table and methodology.
    """

    html = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    headings = re.finditer(
        r"<h4\b[^>]*>\s*Table\s+5\s*-\s*\d+\s*</h4>",
        html,
        flags=re.IGNORECASE,
    )
    header: list[str] | None = None
    uae_row: list[str] | None = None
    for heading in headings:
        table_start = html.find("<table", heading.end())
        table_end = html.find("</table>", table_start)
        if table_start < 0 or table_end < 0:
            continue
        parser = _OpecTableParser()
        parser.feed(html[table_start : table_end + len("</table>")])
        candidate_header = next(
            (
                row
                for row in parser.rows
                if row and row[0].casefold() == "secondary sources"
            ),
            None,
        )
        candidate_uae_row = next(
            (row for row in parser.rows if row and row[0].casefold() == "uae"),
            None,
        )
        if candidate_header is not None and candidate_uae_row is not None:
            header = candidate_header
            uae_row = candidate_uae_row
            break
    if header is None or uae_row is None:
        raise ValueError("OPEC MOMR 缺少 Secondary sources/UAE 原油产量表格")

    month_columns: list[tuple[int, date, str]] = []
    for column, value in enumerate(header[1:], start=1):
        match = re.fullmatch(
            r"(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
            r"(?P<year>\d{2})",
            value,
            flags=re.IGNORECASE,
        )
        if match is None:
            continue
        month = datetime.strptime(match.group("month"), "%b").month
        year = 2000 + int(match.group("year"))
        month_columns.append(
            (column, date(year, month, calendar.monthrange(year, month)[1]), value)
        )

    observations: list[ProductionObservation] = []
    for column, period, source_period in month_columns:
        if column >= len(uae_row):
            continue
        value = uae_row[column].replace("*", "").strip()
        if value in {"", "..", "—", "-"}:
            continue
        observations.append(
            ProductionObservation(
                period=period,
                production_bpd=_positive_number(value, field="OPEC 原油产量") * 1_000,
                source_period=f"{period:%Y-%m}",
            )
        )
    if not observations:
        raise ValueError("OPEC MOMR Secondary sources 表格没有 UAE 月度原油产量")
    return observations


def parse_opec_production_reports(
    paths: list[Path],
) -> list[ProductionObservation]:
    """Parse reports newest-first and keep the newest revision per month."""

    observations: dict[date, ProductionObservation] = {}
    for path in paths:
        for item in parse_opec_latest_production(path.read_bytes()):
            observations.setdefault(
                item.period,
                replace(item, source_file=path.name),
            )
    if not observations:
        raise ValueError("OPEC MOMR 历史月报没有有效的阿联酋原油产量")
    return [observations[key] for key in sorted(observations)]


def _opec_supply_sort_key(path: Path) -> int:
    """Return the numeric archive id so revisions are applied newest-first."""

    match = re.search(r"momr_supply_(\d+)\.html$", path.name)
    return int(match.group(1)) if match else -1


def parse_brent_xls(payload: bytes) -> list[PriceObservation]:
    """Parse the official EIA ``RBRTEd.xls`` daily history workbook."""

    try:
        frame = pd.read_excel(BytesIO(payload), sheet_name="Data 1", header=None)
    except Exception as exc:  # noqa: BLE001 - expose a source-specific error
        raise ValueError("EIA Brent 价格文件无法读取") from exc

    header_rows = [
        row_index
        for row_index in range(frame.shape[0])
        if any(str(value).strip() == "Date" for value in frame.iloc[row_index].tolist())
    ]
    if not header_rows:
        raise ValueError("EIA Brent 价格文件缺少 Date 表头")
    header_row = header_rows[0]
    date_column = next(
        column
        for column, value in enumerate(frame.iloc[header_row].tolist())
        if str(value).strip() == "Date"
    )
    price_column = date_column + 1
    if price_column >= frame.shape[1]:
        raise ValueError("EIA Brent 价格文件缺少价格列")

    observations: dict[date, PriceObservation] = {}
    for row_index in range(header_row + 1, frame.shape[0]):
        raw_date = frame.iat[row_index, date_column]
        raw_price = frame.iat[row_index, price_column]
        if pd.isna(raw_date) and pd.isna(raw_price):
            continue
        parsed_date = pd.to_datetime(raw_date, errors="coerce")
        if pd.isna(parsed_date):
            raise ValueError(f"EIA Brent 第 {row_index + 1} 行日期无效：{raw_date!r}")
        if pd.isna(raw_price) or str(raw_price).strip() == "":
            continue
        observation = PriceObservation(
            period=parsed_date.date(),
            price_usd_bbl=_positive_number(raw_price, field="Brent 价格"),
        )
        previous = observations.get(observation.period)
        if previous is not None and previous != observation:
            raise ValueError(f"EIA Brent 存在重复日期：{observation.period}")
        observations[observation.period] = observation

    if not observations:
        raise ValueError("EIA Brent 价格文件没有有效观测")
    return [observations[key] for key in sorted(observations)]


def parse_brent_api(payload: bytes | dict) -> list[PriceObservation]:
    """Validate a complete official RBRTE daily API response in ``payload``."""

    content = json.loads(payload) if isinstance(payload, bytes) else payload
    if not isinstance(content, dict):
        raise ValueError("EIA API response must be an object")
    response = content.get("response", {})
    if not isinstance(response, dict):
        raise ValueError("EIA API response has an invalid response object")
    data = response.get("data")
    if response.get("frequency") != "daily" or not isinstance(data, list):
        raise ValueError("EIA API response must contain daily observations")
    if len(data) != int(response.get("total", -1)):
        raise ValueError("EIA API response is incomplete; all pages are required")
    observations: dict[date, PriceObservation] = {}
    seen: set[date] = set()
    for row in data:
        if not isinstance(row, dict):
            raise ValueError("EIA API observation must be an object")
        if row.get("series") != "RBRTE" or row.get("units") != "$/BBL":
            raise ValueError("EIA API returned a different series or units")
        text = str(row.get("period", ""))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise ValueError("EIA API returned an invalid daily period")
        period = date.fromisoformat(text)
        if period > datetime.now(timezone.utc).date():
            raise ValueError("EIA API returned a future spot-price observation")
        if period in seen:
            raise ValueError("EIA API returned duplicate daily observations")
        seen.add(period)
        if row.get("value") is None:
            continue
        observations[period] = PriceObservation(
            period=period,
            price_usd_bbl=_positive_number(row["value"], field="Brent 价格"),
        )
    if not observations:
        raise ValueError("EIA API returned no valid Brent observations")
    return [observations[key] for key in sorted(observations)]


def _brent_api_raw_path() -> Path:
    return PRICE_RAW_PATH.with_suffix(".api.json")


def combine_brent_observations(
    workbook: list[PriceObservation], api: list[PriceObservation]
) -> tuple[list[PriceObservation], set[date], int]:
    """Reconcile ``workbook`` and ``api`` daily observations.

    Preserve the established XLS value on a conflicting common date. The API
    supplements dates absent from the workbook. Return observations, API-only
    dates, and the number of conflicting common-date values.
    """

    workbook_rows = {item.period: item for item in workbook}
    api_rows = {item.period: item for item in api}
    api_only = set(api_rows) - set(workbook_rows)
    conflicts = sum(
        workbook_rows[period].price_usd_bbl != api_rows[period].price_usd_bbl
        for period in set(workbook_rows) & set(api_rows)
    )
    combined = {**api_rows, **workbook_rows}
    return [combined[key] for key in sorted(combined)], api_only, conflicts


def _require_brent_coverage(stored: set[date], observations: list[PriceObservation]) -> None:
    """Reject deletion of ``stored`` dates absent from fresh ``observations``."""

    missing = stored - {item.period for item in observations}
    if missing:
        raise ValueError(
            f"EIA refresh omits {len(missing)} stored dates; refusing historical row deletion"
        )


def _download_brent_api() -> str:
    """Download every RBRTE API page before atomically replacing the raw input."""

    api_key = os.environ.get("HTFA_EIA_API_KEY", "").strip() or "DEMO_KEY"
    data: list[dict] = []
    total: int | None = None
    offset = 0
    while total is None or offset < total:
        params = {
            "api_key": api_key,
            "frequency": "daily",
            "data[0]": "value",
            "facets[series][]": "RBRTE",
            "sort[0][column]": "period",
            "sort[0][direction]": "asc",
            "offset": offset,
            "length": _EIA_PAGE_SIZE,
        }
        payload = json.loads(fetch_bytes(EIA_BRENT_API_URL + "?" + urlencode(params)))
        response = payload.get("response", {})
        page_total = int(response.get("total", 0))
        if total is None:
            total = page_total
            if not 0 < total <= 100_000:
                raise ValueError("EIA API returned an invalid series size")
        elif page_total != total:
            raise ValueError("EIA API series changed during pagination; retry the refresh")
        batch = response.get("data")
        if (
            response.get("frequency") != "daily"
            or not isinstance(batch, list)
            or len(batch) != min(_EIA_PAGE_SIZE, total - offset)
        ):
            raise ValueError("EIA API returned an incomplete daily page")
        data.extend(batch)
        offset += len(batch)
    combined = {
        "source_url": EIA_BRENT_API_URL,
        "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "response": {"frequency": "daily", "total": total, "data": data},
    }
    observations = parse_brent_api(combined)
    target = _brent_api_raw_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".tmp", dir=target.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump(combined, handle, ensure_ascii=False)
        os.replace(temporary, target)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return f"{target.name}:downloaded/API ({len(observations)} observations)"


def parse_imf_dubai_xml(payload: bytes | str) -> list[DubaiPriceObservation]:
    """Parse IMF PCPS SDMX XML for the monthly Dubai/Fateh series.

    The IMF API returns periods such as ``2026-M08``. The workbook's monthly
    convention is month-end, so the parsed period is normalized to the last
    calendar day of the observation month.
    """

    try:
        from xml.etree import ElementTree

        root = ElementTree.fromstring(
            payload if isinstance(payload, bytes) else payload.encode("utf-8")
        )
    except Exception as exc:  # noqa: BLE001 - expose a source-specific error
        raise ValueError("IMF 迪拜原油 API XML 无法读取") from exc

    observations: dict[date, DubaiPriceObservation] = {}
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "Obs":
            continue
        period_text = element.attrib.get("TIME_PERIOD", "")
        match = re.fullmatch(r"(?P<year>\d{4})-M(?P<month>\d{2})", period_text)
        if match is None:
            raise ValueError(
                f"IMF 迪拜原油 API 存在无效月份：{period_text!r}"
            )
        raw_price = element.attrib.get("OBS_VALUE")
        if raw_price is None or raw_price.strip() in {"", "."}:
            continue
        year = int(match.group("year"))
        month = int(match.group("month"))
        if not 1 <= month <= 12:
            raise ValueError(f"IMF 迪拜原油 API 存在无效月份：{period_text!r}")
        month_end = date(
            year,
            month,
            calendar.monthrange(year, month)[1],
        )
        observation = DubaiPriceObservation(
            period=month_end,
            price_usd_bbl=_positive_number(raw_price, field="迪拜原油价格"),
        )
        previous = observations.get(observation.period)
        if previous is not None and previous != observation:
            raise ValueError(f"IMF 迪拜原油存在重复月份：{observation.period}")
        observations[observation.period] = observation

    if not observations:
        raise ValueError("IMF 迪拜原油 API 没有有效观测")
    return [observations[key] for key in sorted(observations)]


def _dictionary_rows() -> list[dict[str, object]]:
    return [
        {
            "indicator_name": PRODUCTION_INDICATOR,
            "frequency": "月度",
            "unit": "桶/天",
            "source": PRODUCTION_SOURCE,
            "type": "产量",
            "industry": "能源",
            "updated_at": date.today(),
        },
        {
            "indicator_name": PRICE_INDICATOR,
            "frequency": "日度",
            "unit": "美元/桶",
            "source": PRICE_SOURCE,
            "type": "价格",
            "industry": "能源",
            "updated_at": date.today(),
        },
        {
            "indicator_name": DUBAI_PRICE_INDICATOR,
            "frequency": "月度",
            "unit": "美元/桶",
            "source": DUBAI_PRICE_SOURCE,
            "type": "价格",
            "industry": "能源",
            "updated_at": date.today(),
        },
    ]


def _download_opec(*, force: bool, existing_latest: date | None) -> str:
    notes = []
    download_file(
        OPEC_MOMR_HOME_URL,
        OPEC_HOME_RAW_PATH,
        # 首页链接会随月报切换，不能按固定文件名长期复用旧首页。
        force=True,
        min_bytes=10_000,
        browser_transport=True,
    )
    momr_home = OPEC_HOME_RAW_PATH.read_bytes()
    current_supply_url = discover_opec_supply_url(momr_home)
    current_status = download_file(
        current_supply_url,
        OPEC_RAW_PATH,
        # 当前月报的 World oil supply 页面会随新一期月报切换。
        force=True,
        min_bytes=10_000,
        referer=OPEC_MOMR_HOME_URL,
        browser_transport=True,
    )
    notes.append(f"{OPEC_RAW_PATH.name}:{current_status}")

    current = parse_opec_latest_production(OPEC_RAW_PATH.read_bytes())
    if not force and existing_latest and current[0].period <= existing_latest <= current[-1].period:
        return "；".join(notes)

    archive_links = discover_opec_archive_links(momr_home)[:36]
    for release_date, archive_url in archive_links:
        report_id = archive_url.rstrip("/").rsplit("/", 1)[-1]
        archive_path = RAW_DIR / f"momr_archive_{report_id}.html"
        archive_status = download_file(
            archive_url,
            archive_path,
            force=force,
            min_bytes=10_000,
            referer=OPEC_MOMR_HOME_URL,
            browser_transport=True,
        )
        archive_supply_url = discover_opec_supply_url(archive_path.read_bytes())
        supply_path = RAW_DIR / f"momr_supply_{report_id}.html"
        supply_status = download_file(
            archive_supply_url,
            supply_path,
            force=force,
            min_bytes=10_000,
            referer=archive_url,
            browser_transport=True,
        )
        notes.append(
            f"{release_date:%Y-%m}:{archive_status}/{supply_status}"
        )
    return "；".join(notes)


def _parse_opec_pdf_pages(pages, *, report_month):
    """Read only the secondary-source tb/d table, never direct communication."""
    matches = []
    for text in pages:
        heading = re.search(
            r"Table\s+5\s*[-–]\s*\d+\s*:\s*(?:DoC|OPEC)\s+crude oil production"
            r"\s+based on\s+secondary sources,\s*tb/d", text, re.I,
        )
        if heading is None:
            continue
        section = text[heading.end():]
        section = re.split(r"\b(?:Notes:|Source:|Table\s+5\s*[-–]\s*\d+\s*:)", section, maxsplit=1, flags=re.I)[0]
        row = re.search(r"(?m)^\s*UAE[ \t]+([^\r\n]+)", section)
        if row is None:
            raise ValueError("OPEC PDF secondary-source table lacks UAE")
        header = section[:row.start()]
        # Identify the numeric column header, not any other country data.
        month_pattern = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{2}"
        month_header = next((line for line in header.splitlines()
                             if len(re.findall(month_pattern, line, re.I)) >= 2), None)
        if month_header is None:
            raise ValueError("OPEC PDF lacks monthly column headers")
        columns = re.findall(month_pattern + r"|\b[1-4]Q\d{2}\b|\b20\d{2}\b",
                             month_header, re.I)
        values = row.group(1).split()
        # One final column is the month-on-month change.
        if len(values) != len(columns) + 1:
            raise ValueError("OPEC PDF UAE column count mismatch")
        observations = []
        for label, value in zip(columns, values):
            if not re.fullmatch(month_pattern, label, re.I):
                continue
            period = datetime.strptime(label, "%b %y").date()
            period = period.replace(day=calendar.monthrange(period.year, period.month)[1])
            if period >= report_month:
                raise ValueError("OPEC PDF observation is not a completed report month")
            observations.append(ProductionObservation(
                period, _positive_number(value, field="OPEC PDF production") * 1000,
                f"{period:%Y-%m}",
            ))
        if not observations or len({item.period for item in observations}) != len(observations):
            raise ValueError("OPEC PDF monthly observations missing or duplicate")
        matches.append(observations)
    if len(matches) != 1:
        raise ValueError("OPEC PDF does not contain exactly one secondary-source table")
    observations = sorted(matches[0], key=lambda item: item.period)
    expected = report_month - pd.Timedelta(days=1)
    if observations[-1].period != expected:
        raise ValueError("OPEC PDF does not contain the prior observation month")
    return observations


def _download_opec_pdf():
    """Use the separately published official PDF, with its normal download session."""
    import requests
    from pypdf import PdfReader

    with requests.Session() as session:
        page = session.get(OPEC_PDF_PAGE, timeout=60)
        page.raise_for_status()
        title = re.search(r"Download Monthly Oil Market Report\s*[-–]\s*([A-Za-z]+ \d{4})",
                          page.text, re.I)
        if title is None:
            raise ValueError("OPEC PDF page lacks report month")
        report_month = datetime.strptime(title.group(1), "%B %Y").date().replace(day=1)
        if report_month > date.today().replace(day=1):
            raise ValueError("OPEC PDF page advertises a future report")
        links = re.findall(r"""href\s*=\s*["']([^"']+)["']""", page.text, re.I)
        candidates = {urljoin(OPEC_PDF_PAGE, link.replace("&amp;", "&")) for link in links
                      if "pdf_delivery_momr.php" in link}
        candidates = {url for url in candidates
                      if urlsplit(url).scheme == "https"
                      and urlsplit(url).hostname == "momr.opec.org"
                      and urlsplit(url).path == "/pdf-download/res/pdf_delivery_momr.php"}
        if len(candidates) != 1:
            raise ValueError("OPEC PDF page lacks unique official delivery link")
        response = session.get(next(iter(candidates)), timeout=120,
                               headers={"Referer": OPEC_PDF_PAGE})
        response.raise_for_status()
        if urlsplit(response.url).scheme != "https" or urlsplit(response.url).hostname not in {
            "momr.opec.org", "www.opec.org", "opec.org",
        } or not response.content.startswith(b"%PDF-"):
            raise ValueError("OPEC official download did not return a PDF")
    reader = PdfReader(BytesIO(response.content))
    cover = reader.pages[0].extract_text() or ""
    if not re.search(r"\b" + report_month.strftime("%B %Y") + r"\b", cover, re.I):
        raise ValueError("OPEC PDF cover does not match published report month")
    observations = _parse_opec_pdf_pages(
        (page.extract_text(extraction_mode="layout") or "" for page in reader.pages),
        report_month=report_month,
    )
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"momr-{report_month:%Y-%m}.pdf"
    with tempfile.NamedTemporaryFile(dir=RAW_DIR, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(response.content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return [replace(item, source_file=path.name) for item in observations]


def _prepare_opec(*, force: bool, skip_download: bool, con) -> tuple[list[dict], str]:
    existing_latest = con.execute(f"SELECT max(period) FROM {OPEC_PRODUCTION_TABLE}").fetchone()[0]
    try:
        note = "" if skip_download else _download_opec(force=force, existing_latest=existing_latest)
    except HTTPError as exc:
        if exc.code not in {403, 404, 408, 429, 500, 502, 503, 504}:
            raise
        try:
            observations = _download_opec_pdf()
        except Exception as pdf_error:
            # Preserve both endpoint failures; the fallback must not hide the
            # original cause or turn a failed online attempt into a success.
            raise RuntimeError(
                f"OPEC interactive edition HTTP {exc.code}; official PDF: "
                f"{type(pdf_error).__name__}: {pdf_error}"
            ) from pdf_error
        note = f"Official OPEC PDF {OPEC_PDF_PAGE}; interactive edition HTTP {exc.code}"
    else:
        paths = [OPEC_RAW_PATH, *sorted(
            RAW_DIR.glob("momr_supply_*.html"), key=_opec_supply_sort_key, reverse=True,
        )]
        observations = parse_opec_production_reports(paths)
    if existing_latest and observations[-1].period < existing_latest:
        raise ValueError(f"OPEC 月报早于现有数据 {existing_latest}")
    if existing_latest and observations[-1].period > existing_latest:
        incoming = {item.period for item in observations}
        cursor = existing_latest
        latest = observations[-1].period
        while cursor < latest:
            next_month = cursor.replace(day=1) + pd.offsets.MonthEnd(2)
            cursor = next_month.date()
            if cursor not in incoming:
                raise ValueError(f"OPEC 月报缺少 {cursor:%Y-%m}，拒绝跳过缺期")
    rows = [
        {
            "period": item.period,
            "production_bpd": item.production_bpd,
            "source_period": item.source_period,
            "source_file": item.source_file or OPEC_RAW_PATH.name,
        }
        for item in observations
    ]
    return rows, f"OPEC {len(rows)} 月；{note}"


def _prepare_brent(*, force: bool, skip_download: bool, con) -> tuple[list[dict], str]:
    note = ""
    if not skip_download:
        note = _download_brent_api()
        status = download_file(
            EIA_BRENT_XLS_URL, PRICE_RAW_PATH, force=True, min_bytes=256,
            referer=EIA_BRENT_XLS_URL,
        )
        note += f"；{PRICE_RAW_PATH.name}:{status}"

    api_path = _brent_api_raw_path()
    if not skip_download and not api_path.is_file():
        raise FileNotFoundError(api_path)
    api_prices = parse_brent_api(api_path.read_bytes()) if api_path.is_file() else []
    workbook_prices = (
        parse_brent_xls(PRICE_RAW_PATH.read_bytes()) if PRICE_RAW_PATH.is_file() else []
    )
    prices, api_only, price_conflicts = combine_brent_observations(workbook_prices, api_prices)
    stored_dates = {
        row[0] for row in con.execute(f"SELECT period FROM {EIA_PRICE_TABLE}").fetchall()
    }
    _require_brent_coverage(stored_dates, prices)
    rows = [
        {
            "period": item.period,
            "price_usd_bbl": item.price_usd_bbl,
            "source_file": api_path.name if item.period in api_only else PRICE_RAW_PATH.name,
        }
        for item in prices
    ]
    return rows, (
        f"Brent {len(rows)} 日；EIA API 补足 XLS 缺失日期 {len(api_only)} 条；"
        f"同日差异 {price_conflicts} 条按原 XLS 口径保留；{note}"
    )


def _prepare_dubai(*, force: bool, skip_download: bool, con) -> tuple[list[dict], str]:
    note = ""
    if not skip_download:
        status = download_file(
            IMF_DUBAI_API_URL, DUBAI_RAW_PATH, force=True, min_bytes=256,
            referer=IMF_DUBAI_API_URL,
        )
        note = f"{DUBAI_RAW_PATH.name}:{status}"
    rows = [
        {"period": item.period, "price_usd_bbl": item.price_usd_bbl,
         "source_file": DUBAI_RAW_PATH.name}
        for item in parse_imf_dubai_xml(DUBAI_RAW_PATH.read_bytes())
    ]
    return rows, f"迪拜原油 {len(rows)} 月；{note}"


@dataclass(frozen=True)
class OilSeries:
    table: str
    value_column: str
    sheet: str
    title: str
    indicator: str
    frequency: str
    unit: str
    source: str


_SERIES = {
    "opec": OilSeries(OPEC_PRODUCTION_TABLE, "production_bpd", PRODUCTION_SHEET,
                      "阿联酋原油产量（OPEC MOMR）", PRODUCTION_INDICATOR,
                      "月度", "桶/天", PRODUCTION_SOURCE),
    "brent": OilSeries(EIA_PRICE_TABLE, "price_usd_bbl", PRICE_SHEET,
                       "Brent 原油现货价（EIA）", PRICE_INDICATOR,
                       "日度", "美元/桶", PRICE_SOURCE),
    "dubai": OilSeries(DUBAI_PRICE_TABLE, "price_usd_bbl", DUBAI_PRICE_SHEET,
                       "迪拜原油月度均价（IMF PCPS）", DUBAI_PRICE_INDICATOR,
                       "月度", "美元/桶", DUBAI_PRICE_SOURCE),
}


def update_series(
    con, *, components: tuple[str, ...], force: bool = False, skip_download: bool = False,
) -> dict[str, object]:
    """Download and write only the selected independent oil series."""
    prepare = {"opec": _prepare_opec, "brent": _prepare_brent, "dubai": _prepare_dubai}
    batches = []
    for component in components:
        series = _SERIES[component]
        rows, note = prepare[component](con=con, force=force, skip_download=skip_download)
        if not rows:
            raise ValueError(f"{series.indicator} 没有有效观测")
        batches.append((series, rows, f"{note.rstrip('；')}；截至 {rows[-1]['period']}"))

    names = {series.indicator for series, _, _ in batches}
    with transaction(con):
        for series, rows, _ in batches:
            if series.table == OPEC_PRODUCTION_TABLE:
                db.merge_observations(con, series.table, rows, ("period",),
                                      value_column=series.value_column)
            else:
                db.replace(con, series.table, rows)
        db.upsert_dictionary_rows(con, [
            row for row in _dictionary_rows() if row["indicator_name"] in names
        ])
    return {
        "status": "ok",
        "rows": sum(len(rows) for _, rows, _ in batches),
        "note": "；".join(note for _, _, note in batches),
    }


def update(con, *, force: bool = False, skip_download: bool = False) -> dict[str, object]:
    """Retain the combined entry point for callers requesting all oil series."""
    return update_series(con, components=tuple(_SERIES), force=force,
                         skip_download=skip_download)


def merge_series(workbook_path: Path, *, components: tuple[str, ...]) -> dict[str, object]:
    """Build selected sheets from DuckDB without requiring unrelated series."""
    specs = []
    with db.connect(read_only=True) as con:
        for component in components:
            series = _SERIES[component]
            rows = con.execute(
                f"SELECT period, {series.value_column} FROM {series.table} ORDER BY period"
            ).fetchall()
            if not rows:
                raise ValueError(f"{series.indicator} 没有可发布的观测")
            specs.append({
                "name": series.sheet,
                "title": series.title,
                "indicators": [series.indicator],
                "metadata": {series.indicator: {
                    "frequency": series.frequency, "unit": series.unit, "source": series.source,
                }},
                "rows": [(period, {series.indicator: value}) for period, value in rows],
            })

    counts = write_indicator_sheets(Path(workbook_path), specs)
    return {
        "status": "ok",
        "rows": sum(counts.values()),
        "note": "已重建 " + "、".join(f"{name} {count} 行" for name, count in counts.items()),
    }


def merge(workbook_path: Path) -> dict[str, object]:
    """Retain the combined workbook entry point."""
    return merge_series(workbook_path, components=tuple(_SERIES))


__all__ = [
    "EIA_BRENT_XLS_URL",
    "EIA_PRICE_TABLE",
    "IMF_DUBAI_API_URL",
    "DUBAI_PRICE_TABLE",
    "DUBAI_PRICE_SHEET",
    "DUBAI_PRICE_INDICATOR",
    "DUBAI_PRICE_SOURCE",
    "DUBAI_RAW_PATH",
    "OPEC_MOMR_HOME_URL",
    "OPEC_HOME_RAW_PATH",
    "OPEC_PRODUCTION_TABLE",
    "OPEC_RAW_PATH",
    "PRICE_INDICATOR",
    "PRICE_RAW_PATH",
    "PRICE_SHEET",
    "PRODUCTION_INDICATOR",
    "PRODUCTION_SHEET",
    "PriceObservation",
    "DubaiPriceObservation",
    "ProductionObservation",
    "merge",
    "parse_brent_xls",
    "parse_imf_dubai_xml",
    "parse_opec_latest_production",
    "parse_opec_production_reports",
    "discover_opec_archive_links",
    "discover_opec_supply_url",
    "update",
]
