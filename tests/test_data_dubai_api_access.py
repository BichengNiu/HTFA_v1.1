from types import SimpleNamespace

import pytest

from htfa.monitoring.uae.jobs.verify_data_dubai_access import DATASETS, verify_access


@pytest.fixture(autouse=True)
def local_fake_session(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def response(status, payload):
    return SimpleNamespace(status_code=status, json=lambda: payload)


def session(*, denied=None, repeat=False, missing=False, health=True):
    def post(url, **kwargs):
        assert url.startswith("https://stg-apis.data.dubai/secure/ssis/")
        assert kwargs["json"]["grant_type"] == "client_credentials"
        assert kwargs["headers"]["x-DDA-SecurityApplicationIdentifier"] == "private-id"
        assert kwargs["allow_redirects"] is False
        return response(200, {"access_token": "private-token"})

    def get(url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer private-token"
        if url.endswith("/health"):
            return response(200, {"status": "success" if health else "error"})
        name, (_, key, fields) = next((name, info) for name, info in DATASETS.items() if url.endswith(info[0]))
        if denied == name:
            return response(403, {"error": "private-value"})
        page = 1 if repeat else kwargs["params"]["page"]
        rows = [{**dict.fromkeys(fields, "private-value"), key: page * 10 + i} for i in range(5)]
        if missing:
            rows[0].pop(fields[-1])
        return response(200, {"results": rows})
    return SimpleNamespace(post=post, get=get)


def test_gateway_and_all_pages():
    result = verify_access(session(), "private-id", "private-key", "private-secret")
    assert result["status"] == "ok"
    assert result["publication_permitted"] is False
    assert "private" not in str(result)


def test_missing_credentials_and_environment():
    with pytest.raises(ValueError, match="Missing DATA_DUBAI"):
        verify_access(None, "", "", "")
    with pytest.raises(ValueError, match="STG or PROD"):
        verify_access(None, "a", "b", "c", environment="OTHER")


def test_oauth_failure_does_not_expose_body():
    s = SimpleNamespace(post=lambda *a, **k: response(401, {"error": "private-secret"}))
    with pytest.raises(RuntimeError, match="HTTP 401") as exc:
        verify_access(s, "private-id", "private-key", "private-secret")
    assert "private" not in str(exc.value)


def test_dataset_permissions_are_independent():
    result = verify_access(session(denied="dld"), "private-id", "private-key", "private-secret")
    assert result["status"] == "error"
    assert result["sources"]["ded"]["status"] == "ok"
    assert result["sources"]["dld"]["http_statuses"] == [403, 403]


@pytest.mark.parametrize("options", [{"repeat": True}, {"missing": True}])
def test_repeated_pages_or_missing_fields_fail_closed(options):
    result = verify_access(session(**options), "private-id", "private-key", "private-secret")
    assert result["status"] == "error"


def test_health_failure_stops_data_calls():
    with pytest.raises(RuntimeError, match="health HTTP 200"):
        verify_access(session(health=False), "private-id", "private-key", "private-secret")
