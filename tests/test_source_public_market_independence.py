from datetime import date

import pytest

from htfa.monitoring.uae.jobs import db, source_public_market as market


def test_market_group_failure_does_not_block_independent_series(monkeypatch, tmp_path):
    monkeypatch.setattr(market, "RAW_DIR", tmp_path)
    prior, latest = date(2026, 11, 29), date(2026, 11, 30)
    def row(indicator, period, value):
        return {"period": period, "indicator": indicator, "value": value, "source_url": "official"}
    def denied():
        raise RuntimeError("HTTP 403")
    groups = (
        ("eibor", (market.EIBOR_ON, market.EIBOR_YEAR),
         lambda: [row(market.EIBOR_ON, latest, 4), row(market.EIBOR_YEAR, latest, 5)]),
        ("effr", (market.EFFR,), lambda: [row(market.EFFR, latest, 4)]),
        ("dfm", (market.DFM,), lambda: [row(market.DFM, latest, 100)]),
        ("adx", (market.ADX,), denied),
        ("cny", (market.CNY,), lambda: [row(market.CNY, latest, 0.5)]),
    )
    monkeypatch.setattr(market, "_groups", lambda _: groups)
    with db.connect(":memory:") as con:
        db.init_schema(con)
        con.execute(f"CREATE TABLE IF NOT EXISTS {market.TABLE} (period DATE, indicator VARCHAR, value DOUBLE, source_url VARCHAR, PRIMARY KEY(period,indicator))")
        con.execute(f"INSERT INTO {market.TABLE} VALUES (?,?,?,?)", [prior, market.ADX, 99, "official"])
        result = market.update(con)
        assert result["status"] == "partial" and result["rows"] == 5
        assert result["source_results"]["adx"]["status"] == "error"
        assert con.execute(f"SELECT period,value FROM {market.TABLE} WHERE indicator=?", [market.ADX]).fetchall() == [(prior, 99)]
        assert con.execute(f"SELECT count(*) FROM {market.TABLE} WHERE period=?", [latest]).fetchone() == (5,)


def test_market_all_failed_is_not_success(monkeypatch, tmp_path):
    monkeypatch.setattr(market, "RAW_DIR", tmp_path)
    def denied():
        raise RuntimeError("HTTP 403")
    monkeypatch.setattr(market, "_groups", lambda _: (("adx", (market.ADX,), denied),))
    with db.connect(":memory:") as con:
        db.init_schema(con)
        with pytest.raises(RuntimeError, match="All public market groups failed"):
            market.update(con)
