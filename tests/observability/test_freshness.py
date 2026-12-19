"""Is the cost data as recent as its publication deadline says it should be?"""

from datetime import date

import duckdb
import pytest
from fastapi.testclient import TestClient

from finops_agent.api.serve import create_served_app
from finops_agent.observability.freshness import data_freshness, expected_latest, months_between
from finops_agent.observability.metrics import reset_metrics


@pytest.mark.parametrize(
    ("today", "deadline", "expected"),
    [
        (date(2026, 6, 22), 25, "2026-04"),  # before the deadline: May may still be closing
        (date(2026, 6, 25), 25, "2026-05"),
        (date(2026, 1, 3), 25, "2025-11"),
        (date(2026, 1, 26), 25, "2025-12"),
    ],
)
def test_the_month_that_should_be_published(today, deadline, expected):
    assert expected_latest(today, deadline) == expected


def test_months_between():
    assert months_between("2025-11", "2026-02") == 3
    assert months_between("2026-05", "2026-05") == 0


def test_a_source_behind_its_deadline_is_stale(gold_path):
    on_time = data_freshness(gold_path, date(2026, 6, 26), 25)
    assert {row["provider"] for row in on_time} == {"AWS", "AZURE", "ONPREM"}
    assert all(not row["stale"] and row["latest_period"] == "2026-05" for row in on_time)
    # Two months on, nothing new was published: every source is two months behind.
    late = data_freshness(gold_path, date(2026, 8, 26), 25)
    assert {row["months_behind"] for row in late} == {2}
    # A publication dated after "today" is not counted yet.
    early = data_freshness(gold_path, date(2026, 6, 21), 25)
    aws = next(row for row in early if row["provider"] == "AWS")
    assert aws["latest_period"] == "2026-04" and aws["published_on"] == "2026-05-21"


def test_late_data_shows_on_readiness_and_metrics_without_making_the_service_unready(
    gold_path, tmp_path
):
    import shutil

    late_gold = tmp_path / "late.duckdb"
    shutil.copyfile(gold_path, late_gold)
    with duckdb.connect(str(late_gold)) as target:
        target.execute(
            "DELETE FROM gold.gold_publications WHERE provider = 'AZURE' "
            "AND billing_period >= '2026-04'"
        )
    reset_metrics()
    env = {
        "FINOPS_GOLD_PATH": str(late_gold),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
        "FINOPS_AS_OF": "2026-06-26",
    }
    from finops_agent.api import serve

    original = serve.ensure_gold
    serve.ensure_gold = lambda path, **_: path  # keep the edited file as it is
    try:
        with TestClient(create_served_app(env)) as client:
            ready = client.get("/readyz")
            assert ready.status_code == 200
            rows = {row["provider"]: row for row in ready.json()["data_freshness"]}
            assert rows["AZURE"]["months_behind"] == 2 and rows["AZURE"]["stale"]
            assert rows["AWS"]["months_behind"] == 0
            text = client.get("/metrics").text
            assert 'finops_data_months_behind{provider="AZURE"} 2.0' in text
            assert 'finops_data_months_behind{provider="AWS"} 0.0' in text
    finally:
        serve.ensure_gold = original
