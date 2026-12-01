from datetime import date, datetime

import pytest
import requests

from htfa.monitoring.uae.jobs import db, source_hormuz_attacks as source


def test_public_table_excludes_other_waters_and_unconfirmed_events():
    html = """
    <p>Number of confirmed incidents as at 30 November 2026: 4</p>
    <table><tr><th>Date</th><th>Ship Name</th><th>Location</th><th>Description</th></tr>
    <tr><td>1 November</td><td>A (IMO 9000000)</td><td>Strait of Hormuz</td><td>Damaged.</td></tr>
    <tr><td>1 November</td><td>B</td><td>Gulf of Oman</td><td>Damaged.</td></tr>
    <tr><td>3 November</td><td>C</td><td>Strait of Hormuz</td><td>Near miss. No injuries.</td></tr>
    <tr><td>3 November</td><td>Name withheld</td><td>Strait of Hormuz</td><td>Damaged.</td></tr>
    </table>
    """
    assert source.parse_imo(html) == [
        (date(2026, 11, 1), "A", "9000000", "Strait of Hormuz", source.IMO_URL),
    ]


def test_count_by_ship_and_month_and_retain_previous_data_on_failure(monkeypatch, tmp_path):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 8, 15, tzinfo=tz)

    review = tmp_path / "reviewed.csv"
    review.write_text(
        "event_date,vessel,imo,scope,source_url\n"
        "2026-03-01,A,9000000,海峡内,https://example.org/a\n"
        "2026-03-02,A,,海峡内,https://example.org/b\n"
        "2026-03-03,Renamed A,9000000,进出航道,https://example.org/c\n"
        "2026-04-01,A,9000000,海峡内,https://example.org/d\n"
        "2026-05-01,,,已核查无遇袭,https://example.org/may\n"
        "2026-08-01,A,9000000,海峡内,https://example.org/e\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(source, "REVIEW_PATH", review)
    monkeypatch.setattr(source, "datetime", Clock)
    with db.connect(tmp_path / "test.duckdb") as con:
        db.init_schema(con)
        source.update(con, skip_download=True)
        query = "SELECT value FROM hormuz_attacks_monthly ORDER BY period"
        assert con.execute(query).fetchall() == [(1,), (1,), (0,), (None,), (None,)]
        with monkeypatch.context() as patch:
            def fail(*args, **kwargs):
                raise requests.Timeout("offline")

            patch.setattr(source.requests, "get", fail)
            with pytest.raises(requests.Timeout):
                source.update(con)
        assert con.execute(query).fetchall() == [(1,), (1,), (0,), (None,), (None,)]

        with review.open("a", encoding="utf-8") as handle:
            handle.write("2026-04-03,B,9000001,海峡内,https://example.org/late\n")
        source.update(con, skip_download=True)
        assert con.execute(query).fetchall() == [(1,), (2,), (0,), (None,), (None,)]
