from datetime import date

import duckdb
import pytest

from htfa.monitoring.uae.jobs.data_dubai_api import ApiError, FIELDS
from htfa.monitoring.uae.jobs.data_dubai_history_audit import compare_history, verify_windows


class WindowClient:
    def __init__(self, corrupt=False):
        self.corrupt = corrupt

    def page(self, source, *, page, page_size, filter_expr):
        if page != 1:
            return []
        days = ["2026-11-27", "2026-11-28"]
        start, end = filter_expr.split("'")[1::2]
        rows = []
        for i, day in enumerate(days):
            if start <= day < end or self.corrupt:
                row = dict.fromkeys(FIELDS["ded"], "")
                row.update(register_serial_number=i + 1, issue_date=day)
                rows.append(row)
        return rows


def test_window_partition_and_repeat():
    result = verify_windows(WindowClient(), "ded", date(2026, 11, 27),
                            date(2026, 11, 28), date(2026, 11, 29), page_size=10)
    assert result["status"] == "ok"
    assert result["whole_rows"] == 2
    assert result["publication_permitted"] is False


def test_window_ignored_filter_fails():
    with pytest.raises(ApiError, match="out-of-window"):
        verify_windows(WindowClient(corrupt=True), "ded", date(2026, 11, 27),
                       date(2026, 11, 28), date(2026, 11, 29), page_size=10)


def test_history_missing_key_fails(tmp_path):
    baseline = tmp_path / "old.duckdb"
    with duckdb.connect(str(baseline)) as con:
        con.execute("CREATE TABLE ded_monthly(month DATE, series VARCHAR)")
        con.execute("INSERT INTO ded_monthly VALUES ('2026-10-31', 'enterprise')")
    with duckdb.connect() as con:
        con.execute("CREATE TABLE ded_monthly(month DATE, series VARCHAR)")
        assert compare_history(con, baseline, "ded")["status"] == "failed"
        con.execute("INSERT INTO ded_monthly VALUES ('2026-10-31', 'enterprise')")
        assert compare_history(con, baseline, "ded")["status"] == "ok"
