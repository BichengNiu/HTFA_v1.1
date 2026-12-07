from datetime import date, datetime, timedelta
from decimal import Decimal

import duckdb
import pytest

from htfa.monitoring.uae.jobs import db, source_moet_prices as source
from htfa.monitoring.uae.jobs._moet_client import MoetClient, PriceRecord, SourceDataError, UAE_TIMEZONE
from htfa.monitoring.uae.jobs.history_validation import validate_history


DAY = date(2026, 11, 13)
VERSION = datetime(2026, 11, 13, tzinfo=UAE_TIMEZONE)
RECORD = PriceRecord("1", "2", "3", "Bread", "Loaf", "Bakery", "2.5", "kg",
                     "kg", "2.12345", "kg", "5.25", "Store", "Branch", "Dubai")


@pytest.fixture
def connection():
    with duckdb.connect() as con:
        db.init_schema(con)
        yield con


def test_import_is_idempotent_and_preserves_missing_provenance(tmp_path, connection):
    archive = tmp_path / "prices.duckdb"
    old = DAY - timedelta(days=2)
    with duckdb.connect(str(archive)) as con:
        columns = ", ".join(f"{name} {kind}" for name, kind in source.PRICE_TYPES.items())
        con.execute(f"CREATE TABLE prices_panel ({columns})")
        con.executemany(f"INSERT INTO prices_panel VALUES ({', '.join('?' for _ in source.PRICE_TYPES)})",
                        [(day, *RECORD.as_dict().values()) for day in (old, DAY)])
        con.execute("CREATE TABLE collection_metadata (publication_date DATE, source_updated_at VARCHAR, "
                    "collected_at VARCHAR, source_url VARCHAR)")
        con.execute("INSERT INTO collection_metadata VALUES (?, ?, ?, ?)",
                    [DAY, VERSION.isoformat(), VERSION.isoformat(), source.SOURCE_URL])
        con.execute("CREATE TABLE monitor_metadata (source_updated_at VARCHAR)")
        con.execute("INSERT INTO monitor_metadata VALUES (?)", [VERSION.isoformat()])

    assert source.import_history(connection, archive)["inserted"] == 2
    assert source.import_history(connection, archive)["inserted"] == 0
    assert source.coverage(connection) == [(old, 1, 1, 1), (DAY, 1, 1, 1)]
    assert connection.execute(f"SELECT source_updated_at, collected_at FROM {source.PUBLICATIONS} "
                              "WHERE publication_date = ?", [old]).fetchone() == (None, None)
    assert connection.execute(f"SELECT DISTINCT standardized_price FROM {source.PRICES}").fetchall() == [(Decimal("2.12345"),)]
    with duckdb.connect(str(archive)) as con:
        con.execute("UPDATE prices_panel SET price_aed = 10")
    with pytest.raises(ValueError, match="conflicts"):
        source.import_history(connection, archive)
    assert connection.execute(f"SELECT DISTINCT price_aed FROM {source.PRICES}").fetchall() == [(Decimal("5.250"),)]


def test_update_stores_new_date_and_skips_same_date(monkeypatch, connection):
    monkeypatch.setattr(MoetClient, "fetch_source_updated_at", lambda self: VERSION)
    calls = []
    monkeypatch.setattr(MoetClient, "fetch_snapshot", lambda self: calls.append(True) or [RECORD])
    assert source.update(connection)["rows"] == 1
    assert source.update(connection, force=True)["rows"] == 0
    assert len(calls) == 1
    assert source.coverage(connection) == [(DAY, 1, 1, 1)]
    monkeypatch.setattr(MoetClient, "fetch_source_updated_at", lambda self: VERSION - timedelta(days=1))
    with pytest.raises(ValueError, match="regressed"):
        source.update(connection)
    assert source.coverage(connection) == [(DAY, 1, 1, 1)]


def test_update_rejects_changed_source_and_rolls_back_duplicate_insert(monkeypatch, connection):
    versions = iter([VERSION, VERSION + timedelta(hours=1)])
    monkeypatch.setattr(MoetClient, "fetch_source_updated_at", lambda self: next(versions))
    monkeypatch.setattr(MoetClient, "fetch_snapshot", lambda self: [RECORD])
    with pytest.raises(ValueError, match="changed"):
        source.update(connection)
    assert not db.table_exists(connection, source.PRICES)

    monkeypatch.setattr(MoetClient, "fetch_source_updated_at", lambda self: VERSION)
    monkeypatch.setattr(MoetClient, "fetch_snapshot", lambda self: [RECORD, RECORD])
    with pytest.raises(duckdb.ConstraintException):
        source.update(connection)
    assert not db.table_exists(connection, source.PRICES)


def test_rejects_truncated_official_snapshot(monkeypatch):
    client = MoetClient()
    monkeypatch.setattr(client, "_fetch_page", lambda *args, **kwargs: {"totalCount": 2, "data": [{}]})
    with pytest.raises(SourceDataError, match="complete snapshot"):
        client.fetch_snapshot()


def test_reseeds_from_htfa_and_protects_published_price_history(tmp_path, monkeypatch):
    before, after = (tmp_path / name for name in ("before.duckdb", "after.duckdb"))
    monkeypatch.setattr(MoetClient, "fetch_source_updated_at", lambda self: VERSION)
    monkeypatch.setattr(MoetClient, "fetch_snapshot", lambda self: [RECORD])
    with db.connect(before) as con:
        db.init_schema(con)
        source.update(con)
    with db.connect(after) as con:
        db.init_schema(con)
        assert source.import_history(con, before, from_htfa=True)["inserted"] == 1
    assert validate_history(before, after)["status"] == "ok"
    with db.connect(after) as con:
        con.execute(f"DELETE FROM {source.PRICES}")
    with pytest.raises(ValueError, match="History keys removed: detail.moet_prices"):
        validate_history(before, after)
