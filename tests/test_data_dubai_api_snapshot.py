import csv
from pathlib import Path

import pytest

from htfa.monitoring.uae.jobs.data_dubai_api import ApiError, FIELDS, download_csv
from htfa.monitoring.uae.jobs.verify_data_dubai_access import DATASETS


def row(value):
    data = dict.fromkeys(FIELDS["ded"], "")
    data[DATASETS["ded"][1]] = value
    data["legal_type_desc_en"] = "legal form"
    return data


class Client:
    def __init__(self, pages):
        self.pages = pages

    def page(self, source, *, page, **kwargs):
        return self.pages.get(page, [])


def test_bounded_sample_never_claims_complete(tmp_path):
    path = tmp_path / "sample.csv"
    result = download_csv(Client({1: [row(1)], 2: [row(2)]}), "ded", path, sample_pages=2)
    assert result["rows"] == 2
    assert result["sample_only"] is True
    assert result["publication_permitted"] is False
    assert list(csv.DictReader(path.open(encoding="utf-8")))[0]["legal_type_desc_en"] == "legal form"


def test_full_requires_terminal_page(tmp_path):
    path = tmp_path / "full.csv"
    result = download_csv(Client({1: [row(1)], 2: [row(2)]}), "ded", path, max_pages=3)
    assert result["terminal_empty_page"] is True
    assert result["rows"] == 2
    assert result["publication_permitted"] is False


@pytest.mark.parametrize("pages,expected", [
    ({1: [row(1)], 2: [row(1)]}, "Duplicate primary key"),
    ({1: [row(1)], 2: [row(2)]}, "budget exhausted"),
    ({1: []}, "No Data Dubai records"),
])
def test_failed_scan_preserves_destination(tmp_path, pages, expected):
    path = tmp_path / "existing.csv"
    path.write_text("existing", encoding="utf-8")
    with pytest.raises(ApiError, match=expected):
        download_csv(Client(pages), "ded", path, max_pages=2)
    assert path.read_text(encoding="utf-8") == "existing"


def test_changed_snapshot_rejected(tmp_path):
    class Changing(Client):
        calls = 0

        def page(self, source, *, page, **kwargs):
            if page == 1:
                self.calls += 1
                return [row(self.calls)]
            return []

    with pytest.raises(ApiError, match="Snapshot changed"):
        download_csv(Changing({}), "ded", tmp_path / "snapshot.csv", max_pages=2)
