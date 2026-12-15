from datetime import date
from types import SimpleNamespace

import pytest

from htfa.monitoring.uae.jobs.data_dubai_api import ApiError
from htfa.monitoring.uae.jobs.data_dubai_dld_pilot import compare_sample, main

DAY = date(2026, 12, 1)


@pytest.fixture
def reference(tmp_path):
    path = tmp_path / "DLD.csv"
    path.write_text("transaction_id,instance_date,actual_worth,trans_group_en\n"
                    "one,01-12-2026,100.00,Sales\n"
                    "two,01-12-2026,,Mortgages\n"
                    "three,02-12-2026,500,Sales\n", encoding="utf-8")
    return path


def transaction(key="one", day="2026-12-01T00:00:00", value=100, kind="Sales"):
    return dict(transaction_id=key, instance_date=day, actual_worth=value, trans_group_en=kind)


def test_single_filtered_page_reads_only_and_reports_counts(reference):
    original = reference.read_bytes()
    calls = []
    def page(*args, **kwargs):
        calls.append((args, kwargs))
        return [transaction()]
    result = compare_sample(SimpleNamespace(page=page), reference, DAY)
    assert calls == [(("dld",), {"page": 1, "page_size": 25,
        "filter_expr": "instance_date>='2026-12-01' AND instance_date<'2026-12-02'"})]
    assert result["api_sample_rows"] == 1 and result["csv_day_rows"] == 2
    assert result["status"] == "matched_sample" and result["publication_permitted"] is False
    assert "one" not in str(result) and reference.read_bytes() == original


@pytest.mark.parametrize("rows", [[], [transaction(key="absent")], [transaction(value=501)],
                                  [transaction(kind="Mortgages")]])
def test_unmatched_or_empty_sample_is_not_validated(reference, rows):
    report = compare_sample(SimpleNamespace(page=lambda *a, **kw: rows), reference, DAY)
    assert report["status"] == "not_validated"


@pytest.mark.parametrize("rows,reason", [([transaction(day="2026-12-02")], "date filter"),
                                         ([transaction()] * 2, "duplicate")])
def test_invalid_responses_are_rejected(reference, rows, reason):
    with pytest.raises(ApiError, match=reason):
        compare_sample(SimpleNamespace(page=lambda *a, **kw: rows), reference, DAY)


def test_no_matching_csv_day_means_no_request(reference):
    with pytest.raises(ApiError, match="no API request made"):
        compare_sample(None, reference, date(2025, 12, 1))


def test_actions_cannot_run_pilot(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("sys.argv", ["pilot", "--uae-local", "--official-csv", "unused.csv",
                                    "--date", DAY.isoformat()])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2 and "not GitHub Actions" in capsys.readouterr().err
