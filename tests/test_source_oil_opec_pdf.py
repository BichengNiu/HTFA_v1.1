"""OPEC official PDF source preserves the existing secondary-source definition."""
from datetime import date
from urllib.error import HTTPError

import pytest

from htfa.monitoring.uae.jobs import db, source_oil

TABLE = """
Table 5 – 7: DoC crude oil production based on secondary sources, tb/d
Secondary                         Change
sources       2024 2025 1Q26 2Q26 3Q26 Jul 26 Aug 26 Sep 26 Sep/Aug
Algeria        905  935  972  983  999    995  1,000  1,003       3
UAE          2,969 3,161 2,898 2,668 3,842 3,780 3,831 3,917     86
Total OPEC   26,623 27,619 25,880 19,999 24,322 23,717 24,177 25,097 920
Notes: Totals may not add up.
Table 5 - 8: OPEC crude oil production based on direct communication, tb/d
UAE 2,916 3,119 2,877 2,644 .. .. .. .. ..
"""


def test_pdf_selects_only_secondary_monthly_observations():
    rows = source_oil._parse_opec_pdf_pages([TABLE], report_month=date(2026, 10, 1))
    assert [(row.period, row.production_bpd) for row in rows] == [
        (date(2026, 7, 31), 3780000),
        (date(2026, 8, 31), 3831000),
        (date(2026, 9, 30), 3917000),
    ]


@pytest.mark.parametrize("page", [
    TABLE.replace("secondary sources", "direct communication"),
    TABLE.replace("3,917     86", "86"),
    TABLE.replace("Sep 26", "Oct 26"),
])
def test_pdf_rejects_wrong_table_or_invalid_period(page):
    with pytest.raises(ValueError):
        source_oil._parse_opec_pdf_pages([page], report_month=date(2026, 10, 1))


def test_pdf_fallback_when_interactive_edition_unavailable(monkeypatch):
    def denied(**kwargs):
        raise HTTPError(source_oil.OPEC_MOMR_HOME_URL, 403, "Forbidden", None, None)
    monkeypatch.setattr(source_oil, "_download_opec", denied)
    monkeypatch.setattr(source_oil, "_download_opec_pdf", lambda: source_oil._parse_opec_pdf_pages(
        [TABLE], report_month=date(2026, 10, 1)))
    with db.connect(":memory:") as con:
        db.init_schema(con)
        rows, note = source_oil._prepare_opec(force=False, skip_download=False, con=con)
        assert rows[-1]["period"] == date(2026, 9, 30)
        assert "Official OPEC PDF" in note


def test_both_official_endpoint_failures_remain_visible(monkeypatch):
    def denied(**kwargs):
        raise HTTPError(source_oil.OPEC_MOMR_HOME_URL, 403, "Forbidden", None, None)
    def pdf_denied():
        raise RuntimeError("HTTP Error 429")
    monkeypatch.setattr(source_oil, "_download_opec", denied)
    monkeypatch.setattr(source_oil, "_download_opec_pdf", pdf_denied)
    with db.connect(":memory:") as con:
        db.init_schema(con)
        with pytest.raises(RuntimeError, match="interactive edition HTTP 403; official PDF: RuntimeError: HTTP Error 429"):
            source_oil._prepare_opec(force=False, skip_download=False, con=con)
