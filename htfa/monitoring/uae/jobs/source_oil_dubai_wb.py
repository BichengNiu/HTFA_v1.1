"""Independent World Bank Pink Sheet Dubai price; never overwrite IMF PCPS."""
from calendar import monthrange
from datetime import date, datetime
from html.parser import HTMLParser
from io import BytesIO
import math
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from openpyxl import load_workbook

from . import db
from ._official_download import fetch_bytes
from .paths import DATA_DIR
from .workbook_sheet_writer import write_indicator_sheets

PAGE = "https://www.worldbank.org/en/research/commodity-markets"
TABLE = "world_bank_dubai_monthly"
SHEET = "月度_Dubai_WB"
INDICATOR = "迪拜原油月均价（世界银行）"
SOURCE = "World Bank Commodity Price Data (Pink Sheet)"
RAW = DATA_DIR / "raw" / "oil" / "world_bank_pink_sheet_monthly.xlsx"


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href") or ""
        url = urljoin(PAGE, href)
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.hostname in {"thedocs.worldbank.org", "pubdocs.worldbank.org"}
                and parts.path.endswith("/CMO-Historical-Data-Monthly.xlsx")):
            self.links.add(url)


def discover_monthly_url(payload):
    parser = Links()
    parser.feed(payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload)
    if len(parser.links) != 1:
        raise ValueError("World Bank commodity page lacks a unique official monthly workbook")
    return next(iter(parser.links))


def parse_workbook(payload, *, today=None):
    """Select the exact Dubai USD/bbl column; preserve missing observations."""
    today = today or date.today()
    workbook = load_workbook(BytesIO(payload), read_only=True, data_only=True)
    try:
        sheet = workbook["Monthly Prices"]
        # Historical workbooks may omit machine-readable series codes. Match
        # only the exact official commodity label or code and its own unit.
        headers = list(sheet.iter_rows(min_row=1, max_row=15, values_only=True))
        def normalized(value):
            return " ".join(str(value).split()).casefold()
        labels = {i for row in headers for i, value in enumerate(row)
                  if normalized(value) == "crude oil, dubai"}
        codes = {i for row in headers for i, value in enumerate(row)
                 if normalized(value) == "crude_dubai"}
        candidates = labels | codes
        if len(candidates) != 1:
            raise ValueError("Pink Sheet lacks a unique Dubai crude oil column")
        column = next(iter(candidates))
        if not any(column < len(row) and
                   normalized(row[column]).replace(" ", "") in {
                       "$/bbl", "us$/bbl", "usd/bbl", "($/bbl)", "(us$/bbl)", "(usd/bbl)",
                   }
                   for row in headers):
            raise ValueError("Pink Sheet Dubai series lacks USD/barrel unit")
        rows = {}
        for row in sheet.iter_rows(values_only=True):
            raw = row[0]
            if isinstance(raw, (date, datetime)):
                year, month = raw.year, raw.month
            else:
                match = re.fullmatch(r"(\d{4})[M/\-](\d{2})", str(raw).strip(), re.I)
                if not match:
                    continue
                year, month = map(int, match.groups())
            period = date(year, month, monthrange(year, month)[1])
            if period >= today.replace(day=1):
                continue
            value = row[column] if column < len(row) else None
            if value is None or str(value).strip() in {"", "..", "...", "…", "NA", "N/A"}:
                continue
            value = float(value)
            if not math.isfinite(value) or value <= 0 or period in rows:
                raise ValueError(f"Invalid or duplicate Pink Sheet Dubai observation: {period}")
            rows[period] = value
        if not rows:
            raise ValueError("Pink Sheet contains no valid Dubai observations")
        return sorted(rows.items())
    finally:
        workbook.close()


def update(con, *, force=False, skip_download=False):
    if skip_download:
        url = PAGE
        payload = RAW.read_bytes()
    else:
        url = discover_monthly_url(fetch_bytes(PAGE, browser_transport=True))
        payload = fetch_bytes(url, browser_transport=True)
    observations = parse_workbook(payload)
    db.ensure(con, TABLE, f"CREATE TABLE {TABLE} (period DATE PRIMARY KEY, price_usd_bbl DOUBLE NOT NULL, source_url VARCHAR NOT NULL)")
    previous = {row[0] for row in con.execute(f"SELECT period FROM {TABLE}").fetchall()}
    if previous - {period for period, _ in observations}:
        raise ValueError("Pink Sheet would remove published historical observations")
    rows = [{"period": period, "price_usd_bbl": value, "source_url": url} for period, value in observations]
    with db.transaction(con):
        db.replace(con, TABLE, rows)
        db.upsert_dictionary_rows(con, [{"indicator_name": INDICATOR, "frequency": "月度",
            "unit": "美元/桶", "source": SOURCE, "type": "价格", "industry": "能源", "updated_at": date.today()}])
    if not skip_download:
        # Cache only validated data; the candidate snapshot is independently protected.
        from tempfile import NamedTemporaryFile
        RAW.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(dir=RAW.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
            temporary.replace(RAW)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return {"status": "ok", "rows": len(rows), "latest_source_period": observations[-1][0].isoformat(),
            "note": f"{SOURCE}；截至 {observations[-1][0]}；来源 {url}"}


def merge(workbook_path):
    with db.connect(read_only=True) as con:
        rows = con.execute(f"SELECT period, price_usd_bbl FROM {TABLE} ORDER BY period").fetchall()
    counts = write_indicator_sheets(Path(workbook_path), [{
        "name": SHEET, "title": INDICATOR, "indicators": [INDICATOR],
        "metadata": {INDICATOR: {"frequency": "月度", "unit": "美元/桶", "source": SOURCE}},
        "rows": [(period, {INDICATOR: value}) for period, value in rows],
    }])
    return {"status": "ok", "rows": counts[SHEET], "latest_published_period": rows[-1][0].isoformat(),
            "note": f"{SHEET}；截至 {rows[-1][0]}"}
