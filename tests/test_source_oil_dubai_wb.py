"""Regression tests for official Pink Sheet Dubai price header variants."""
from datetime import date
from io import BytesIO

import pytest
from openpyxl import Workbook

from htfa.monitoring.uae.jobs.source_oil_dubai_wb import parse_workbook


def _payload(header, unit="$/bbl", *, duplicate=False, code=None):
    book = Workbook()
    sheet = book.active
    sheet.title = "Monthly Prices"
    sheet.append(["World Bank Commodity Price Data (The Pink Sheet)"])
    sheet.append([None, "Crude oil, Brent", header,
                  "Crude oil, Dubai" if duplicate else "Crude oil, WTI"])
    sheet.append([None, "$/bbl", unit, "$/bbl"])
    if code is not None:
        sheet.append([None, "CRUDE_BRENT", code, "CRUDE_WTI"])
    sheet.append(["2026M10", 116.8, 102.7, 100.0])
    sheet.append(["2026M11", 89.0, 90.2, 85.0])
    sheet.append(["2026M12", 80.0, 91.0, 80.0])
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


@pytest.mark.parametrize("label,code", [
    ("Crude oil, Dubai", None),
    ("Crude oil,\nDubai", None),
    ("Crude oil, Dubai", "CRUDE_DUBAI"),
    ("", "CRUDE_DUBAI"),
])
def test_dubai_header_variants_keep_completed_november(label, code):
    assert parse_workbook(_payload(label, code=code), today=date(2026, 12, 10)) == [
        (date(2026, 10, 31), 102.7),
        (date(2026, 11, 30), 90.2),
    ]


@pytest.mark.parametrize("label,unit,duplicate", [
    ("Crude oil, Dubai premium", "$/bbl", False),
    ("Crude oil, Dubai", "$/mt", False),
    ("Crude oil, Dubai", "$/bbl", True),
])
def test_reject_ambiguous_wrong_commodity_or_unit(label, unit, duplicate):
    with pytest.raises(ValueError):
        parse_workbook(_payload(label, unit, duplicate=duplicate), today=date(2026, 12, 10))


def test_parenthesized_official_unit():
    assert parse_workbook(_payload("Crude oil, Dubai", "($/bbl)"),
                          today=date(2026, 12, 10))[-1] == (date(2026, 11, 30), 90.2)
