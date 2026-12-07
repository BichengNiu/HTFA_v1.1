from datetime import date, datetime, timezone
from email.utils import format_datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from htfa.monitoring.uae.jobs.refresh_policy import (
    pmi_update_matches, reusable_nepal_pdf, retry_delay,
)


class RefreshPolicyTests(unittest.TestCase):
    def test_pmi_official_period_overrides_web_edit_date(self):
        self.assertTrue(pmi_update_matches('2026-10', '2026-10', '2026-12', date(2026, 12, 4)))
        self.assertTrue(pmi_update_matches('2026-11', '2026-11', '2026-12', date(2026, 12, 7)))

    def test_pmi_no_official_evidence_does_not_accept_mismatch(self):
        self.assertFalse(pmi_update_matches('2026-10', None, '2026-12', date(2026, 12, 4)))
        self.assertFalse(pmi_update_matches('2026-10', '2026-11', '2026-12', date(2026, 12, 7)))

    def test_pmi_rejects_future_and_pre_reference_dates(self):
        self.assertFalse(pmi_update_matches('2026-10', '2026-10', '2027-01', date(2026, 12, 4)))
        self.assertFalse(pmi_update_matches('2026-10', '2026-10', '2026-09', date(2026, 12, 4)))
        self.assertFalse(pmi_update_matches('2026-10', '2026-10', '2026-13', date(2026, 12, 4)))

    def test_nepal_cache_checks_identity_digest_and_magic(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'old.pdf'
            content = b'%PDF-1.7\nfixture'
            path.write_bytes(content)
            record = {'bs_year': 2082, 'bs_month': 1, 'url': 'https://example.org/report.pdf', 'detail_url': 'https://example.org/report'}
            previous = {**record, 'sha256': sha256(content).hexdigest()}
            self.assertTrue(reusable_nepal_pdf(path, record, previous))
            self.assertFalse(reusable_nepal_pdf(path, {**record, 'url': 'https://example.org/revised.pdf'}, previous))
            self.assertFalse(reusable_nepal_pdf(path, record, None))
            path.write_bytes(b'%PDF-1.7\nchanged')
            self.assertFalse(reusable_nepal_pdf(path, record, previous))
            path.write_bytes(b'<html>error</html>')
            self.assertFalse(reusable_nepal_pdf(path, record, record))
            path.unlink()
            self.assertFalse(reusable_nepal_pdf(path, record, previous))

    def test_retry_after_seconds_and_http_date(self):
        now = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
        self.assertEqual(retry_delay('45', 0, now=now, budget_seconds=100), 45)
        self.assertEqual(retry_delay(format_datetime(now.replace(minute=2)), 1, now=now, budget_seconds=180), 120)
        self.assertEqual(retry_delay('bad-header', 2, now=now, budget_seconds=100), 60)

    def test_retry_budget_is_bounded(self):
        now = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
        self.assertIsNone(retry_delay('600', 0, now=now, budget_seconds=300))
        self.assertIsNone(retry_delay('', 3, now=now, budget_seconds=100))
        self.assertEqual(retry_delay('', 3, now=now, budget_seconds=120), 120)


def test_pmi_quality_report_checks_official_reference():
    from htfa.monitoring.uae.jobs import source_pmi as pmi

    obs = [pmi.PmiObservation(f"{2024 + i // 12}-{i % 12 + 1:02d}", 54.8)
           for i in range(34)]
    metadata = {"source_last_update": "20261204000000",
                "official_reference_period": "2026-10"}
    assert pmi.build_quality_report(obs, metadata, today=date(2026, 12, 4))["status"] == "passed"
    metadata["official_reference_period"] = "2026-11"
    assert pmi.build_quality_report(obs, metadata, today=date(2026, 12, 7))["status"] == "failed"


def test_nepal_daily_refresh_downloads_recent_and_reuses_valid_history(tmp_path, monkeypatch):
    from htfa.monitoring.uae.jobs import source_foreign_labour as fl

    monkeypatch.setattr(fl, "DATA_DIR", tmp_path)
    monkeypatch.setattr(fl, "RAW_DIR", tmp_path / "raw")
    records = [{"bs_year": 2083, "bs_month": m, "url": f"https://example.org/{m}.pdf",
                "detail_url": f"https://example.org/{m}"} for m in range(1, 6)]
    monkeypatch.setattr(fl, "discover_nepal_reports", lambda _: records)
    monkeypatch.setattr(fl, "_parse_nepal_pdf", lambda _: ("2026-01", {}))
    previous = []
    for r in records:
        p = fl.RAW_DIR / "nepal" / f"nepal_dofe_2083_{r['bs_month']:02d}.pdf"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"%PDF-fixture")
        previous.append({**r, "sha256": sha256(p.read_bytes()).hexdigest()})
    called = []
    def save(session, url, destination, expected_magic, refresh, *, validator):
        called.append(url)
        validator(destination)
    monkeypatch.setattr(fl, "save_download", save)
    result = fl.download_nepal(None, True, previous_records=previous)
    assert called == [r["url"] for r in reversed(records[2:])]
    assert [r["retrieval"] for r in result[:2]] == ["validated_historical_cache"] * 2
    called.clear()
    fl.download_nepal(None, True, force=True, previous_records=previous)
    assert called == [r["url"] for r in reversed(records)]


def test_nepal_invalid_download_does_not_replace_existing_pdf(tmp_path, monkeypatch):
    import pytest
    from htfa.monitoring.uae.jobs import source_foreign_labour as fl

    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-old")
    monkeypatch.setattr(fl, "get_bytes", lambda *_: (b"%PDF-invalid", "application/pdf"))
    def validate(_):
        raise ValueError("invalid report")
    with pytest.raises(ValueError, match="invalid report"):
        fl.save_download(None, "https://example.org/report.pdf", path, b"%PDF", True,
                         validator=validate)
    assert path.read_bytes() == b"%PDF-old"
    assert not path.with_suffix(".pdf.tmp").exists()


def test_google_trends_retries_transient_status_without_cache_fallback(monkeypatch):
    from types import SimpleNamespace
    from htfa.monitoring.uae.jobs import source_employment as se

    sleeps = []
    monkeypatch.setattr(se.time, "sleep", sleeps.append)
    def raise_error():
        raise RuntimeError("429")
    responses = iter([
        SimpleNamespace(status_code=429, headers={"Retry-After": "20"}, raise_for_status=raise_error),
        SimpleNamespace(status_code=200, headers={}, text='{"ok": true}', raise_for_status=lambda: None),
    ])
    session = SimpleNamespace(get=lambda *args, **kw: next(responses))
    assert se._google_request_json("https://example.org", params={}, session=session) == {"ok": True}
    assert sleeps == [20.0]
