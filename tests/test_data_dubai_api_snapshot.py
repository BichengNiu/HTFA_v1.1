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


def test_production_key_and_documented_pagination(monkeypatch):
    from htfa.monitoring.uae.jobs.data_dubai_api import ApiClient

    calls = []
    class Response:
        status_code = 200
        def json(self, **kwargs):
            return {"results": [dict(row(1), extra_field="discard")]}

    class Session:
        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            return Response()

    monkeypatch.setattr("htfa.monitoring.uae.jobs.data_dubai_api.time.sleep", lambda _: None)
    client = ApiClient(Session(), environment="PROD", access_token="test-only-token")
    assert client.page("ded", page=2, page_size=5) == [row(1)]
    assert len(calls) == 1
    method, url, kwargs = calls[0]
    assert method == "GET" and url.startswith("https://apis.data.dubai/open/")
    assert kwargs["headers"]["x-gateway-apikey"] == "test-only-token"
    assert "Authorization" not in kwargs["headers"]
    assert kwargs["params"]["limit"] == 5 and kwargs["params"]["offset"] == 5
    assert "page" not in kwargs["params"] and "pageSize" not in kwargs["params"]
    assert kwargs["allow_redirects"] is False


def test_production_never_falls_back_to_stg_credentials():
    from htfa.monitoring.uae.jobs.data_dubai_api import ApiClient

    with pytest.raises(ApiError, match="Missing environment-specific"):
        ApiClient(None, environment="PROD", identifier="old", client_id="old", client_secret="old")


def test_prod_timeout_splits_without_changing_logical_offset(monkeypatch):
    from htfa.monitoring.uae.jobs.data_dubai_api import ApiClient

    client = ApiClient(None, environment="PROD", access_token="test-only-token")
    calls = []
    def request(method, path, **kwargs):
        p = kwargs["params"]
        calls.append((p["offset"], p["limit"]))
        if p["limit"] > 10:
            raise ApiError("Data Dubai network failure (ReadTimeout)")
        return {"results": [row(i) for i in range(p["offset"], p["offset"] + p["limit"])]}

    monkeypatch.setattr(client, "_request", request)
    result = client.page("ded", page=3, page_size=20)
    assert calls == [(40, 20), (40, 10), (50, 10)]
    assert [r[DATASETS["ded"][1]] for r in result] == list(range(40, 60))


def test_filtered_scan_preserves_filter_on_boundary_checks(tmp_path):
    expression = "issue_date>='2026-12-01' AND issue_date<'2026-12-02'"
    seen = []
    class Filtered(Client):
        def page(self, source, *, page, **kwargs):
            seen.append(kwargs["filter_expr"])
            return super().page(source, page=page, **kwargs)

    result = download_csv(Filtered({1: [row(1)]}), "ded", tmp_path / "scan.csv",
                          page_size=10, max_pages=2, filter_expr=expression)
    assert result["terminal_empty_page"]
    assert seen == [expression] * 5


def test_full_prod_scan_rejects_server_limit_cap(tmp_path):
    class Capped(Client):
        environment = "PROD"

        def page(self, source, *, page, page_size, **kwargs):
            offset = (page - 1) * page_size
            values = list(range(1, 31))
            return [row(i) for i in values[offset:offset + min(page_size, 10)]]

    with pytest.raises(ApiError, match="Nonempty exact offset"):
        download_csv(Capped({}), "ded", tmp_path / "scan.csv", page_size=100, max_pages=2)


def test_rate_limit_respects_retry_after_and_recovers(monkeypatch):
    from htfa.monitoring.uae.jobs.data_dubai_api import ApiClient

    delays = []
    calls = []
    class Response:
        def __init__(self, status, headers=None):
            self.status_code = status
            self.headers = headers or {}
        def json(self, **kwargs):
            return {"results": [row(1)]}

    class Session:
        def request(self, *args, **kwargs):
            calls.append(1)
            return Response(429, {"Retry-After": "45"}) if len(calls) == 1 else Response(200)

    monkeypatch.setattr("htfa.monitoring.uae.jobs.data_dubai_api.time.sleep", delays.append)
    client = ApiClient(Session(), environment="PROD", access_token="test-token")
    assert client.page("ded", page=1) == [row(1)]
    assert len(calls) == 2 and 45 in delays


def test_rate_limit_budget_fails_closed(monkeypatch):
    from htfa.monitoring.uae.jobs.data_dubai_api import ApiClient

    calls = []
    class Response:
        status_code = 429
        headers = {"Retry-After": "301"}

    class Session:
        def request(self, *args, **kwargs):
            calls.append(1)
            return Response()

    monkeypatch.setattr("htfa.monitoring.uae.jobs.data_dubai_api.time.sleep", lambda _: None)
    client = ApiClient(Session(), environment="PROD", access_token="test-token")
    with pytest.raises(ApiError, match="HTTP 429: retry interval exceeds"):
        client.page("ded", page=1)
    assert len(calls) == 1


def test_exhausted_rate_limit_reports_only_numeric_allowlisted_headers(monkeypatch):
    from htfa.monitoring.uae.jobs.data_dubai_api import ApiClient

    calls = []
    class Response:
        status_code = 429
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "100",
                   "X-RateLimit-Reset": "not-a-number-secret", "Authorization": "private-token"}
    class Session:
        def request(self, *args, **kwargs):
            calls.append(1)
            return Response()
    monkeypatch.setattr("htfa.monitoring.uae.jobs.data_dubai_api.time.sleep", lambda _: None)
    client = ApiClient(Session(), environment="PROD", access_token="test-token")
    with pytest.raises(ApiError, match="HTTP 429") as caught:
        client.page("ded", page=1)
    assert len(calls) == 5
    assert "X-RateLimit-Remaining=0" in str(caught.value)
    assert "X-RateLimit-Limit=100" in str(caught.value)
    assert "secret" not in str(caught.value) and "private-token" not in str(caught.value)
