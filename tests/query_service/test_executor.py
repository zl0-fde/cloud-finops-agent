import pytest

from finops_agent.query_service.executor import DuckDBExecutor, QueryFailed, QueryTimeout


def test_missing_database_says_how_to_build_it(tmp_path):
    with pytest.raises(FileNotFoundError, match="finops_agent.synthetic"):
        DuckDBExecutor(tmp_path / "missing.duckdb")


def test_rows_come_back_as_dicts_with_a_query_id(gold_path):
    executor = DuckDBExecutor(gold_path)
    result = executor.execute(
        "SELECT provider, COUNT(*) AS n FROM gold.dim_provider WHERE provider = ? GROUP BY 1",
        ("AWS",),
        timeout_seconds=5,
    )
    assert result.rows == [{"provider": "AWS", "n": 1}]
    assert result.columns == ("provider", "n")
    assert result.query_id.startswith("q-")
    executor.close()


def test_connection_is_read_only_and_errors_carry_no_sql(gold_path):
    executor = DuckDBExecutor(gold_path)
    with pytest.raises(QueryFailed) as error:
        executor.execute("DELETE FROM gold.dim_provider", (), timeout_seconds=5)
    assert "dim_provider" not in str(error.value)
    executor.close()


def test_a_slow_query_is_cancelled(gold_path):
    executor = DuckDBExecutor(gold_path)
    with pytest.raises(QueryTimeout):
        executor.execute(
            "SELECT SUM((i * 31) % 7) FROM range(200000000000) t(i)", (), timeout_seconds=0.3
        )
    # The connection is still usable after a cancelled query.
    assert executor.execute("SELECT 1 AS one", (), timeout_seconds=5).rows == [{"one": 1}]
    executor.close()
