import duckdb
import pytest

from htfa.monitoring.uae.jobs.compact_database import _attach, compact, validate_copy


def test_compaction_preserves_rows_keys_indexes_and_views(tmp_path):
    original = tmp_path / "before.duckdb"
    candidate = tmp_path / "after.duckdb"
    with duckdb.connect(str(original)) as con:
        con.execute("CREATE SCHEMA detail")
        con.execute("CREATE TABLE detail.prices (day DATE, product VARCHAR, "
                    "price DECIMAL(18,5), PRIMARY KEY (day, product))")
        con.execute("INSERT INTO detail.prices VALUES ('2026-11-13', '001', 1.23456)")
        con.execute("CREATE INDEX price_idx ON detail.prices (price)")
        con.execute("CREATE VIEW detail.prices_view AS SELECT * FROM detail.prices")
        con.execute("CREATE TABLE unrelated (value INT)")
        con.execute("INSERT INTO unrelated VALUES (1), (1), (NULL)")

    assert compact(original, candidate)["tables_verified"] == 2
    with duckdb.connect(str(candidate)) as con:
        assert con.execute("SELECT CAST(price AS VARCHAR) FROM detail.prices_view").fetchone() == ("1.23456",)
        with pytest.raises(duckdb.ConstraintException):
            con.execute("INSERT INTO detail.prices VALUES ('2026-11-13', '001', 2)")
        con.execute("DELETE FROM unrelated WHERE value IS NOT NULL")
        con.execute("INSERT INTO unrelated VALUES (1), (2)")
    with duckdb.connect(":memory:") as con:
        _attach(con, original, "previous", read_only=True)
        _attach(con, candidate, "candidate", read_only=True)
        with pytest.raises(ValueError, match="rows in .*unrelated"):
            validate_copy(con)
