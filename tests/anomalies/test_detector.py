"""Cost anomalies: the rule, the run on synthetic data, scoping and acknowledgement."""

from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from finops_agent.anomalies.detector import AnomalySettings, detect, is_anomaly
from finops_agent.api.serve import create_served_app
from finops_agent.persistence.store import Store
from finops_agent.query_service.executor import DuckDBExecutor
from finops_agent.query_service.service import QueryService

TODAY = date(2026, 6, 22)


@pytest.mark.parametrize(
    ("actual", "history", "flagged"),
    [
        ("1300", ["1000", "1000", "1000"], False),  # +30 % but only 300: too small
        ("12500", ["10000", "10000", "10000"], True),  # +25 %, +2,500
        ("11500", ["10000", "10000", "10000"], False),  # +15 %: below the percent
        ("12500", ["10000", "30000", "10000"], True),  # one earlier spike does not hide it
        ("12500", ["10000", "10000"], False),  # no full baseline yet
        ("5000", ["0", "0", "0"], True),  # a new cost from nothing
        ("8000", ["10000", "10000", "10000"], False),  # a drop is not an anomaly
    ],
)
def test_the_rule(actual, history, flagged):
    result = is_anomaly(Decimal(actual), [Decimal(h) for h in history], AnomalySettings())
    assert result[0] is flagged


@pytest.fixture(scope="module")
def found(gold_path):
    executor = DuckDBExecutor(gold_path)
    store = Store()
    report = detect(QueryService(executor), store, TODAY)
    yield report, store
    executor.close()


def test_the_planted_late_adjustment_is_found_and_called_one_off(found):
    report, store = found
    assert report.period == "2026-05" and report.checked > 100
    by_id = {item["anomaly_id"]: item for item in store.anomalies()}
    late = by_id["PRJ-0105|*|2026-05|SGD"]
    assert (late["baseline"], late["actual"], late["increase"]) == (
        "22400.00",
        "27200.00",
        "4800.00",
    )
    decomposition = late["explanation"]["decomposition"][0]
    # The breakdown is against the baseline month, so it adds up to the increase.
    assert decomposition["total_change"] == late["increase"]
    assert decomposition["credit_adjustment_change"] == "4800.00"
    assert "one-off" in late["explanation"]["notes"][0]
    assert late["fact_ids"] and late["query_ids"]


def test_usage_growth_is_explained_as_usage_and_steady_projects_are_quiet(found):
    _, store = found
    projects = {item["project_id"] for item in store.anomalies()}
    assert "PRJ-0101" not in projects  # a credit lowered it: drops are not anomalies
    assert "PRJ-0102" not in projects  # steady growth of 1 % a month
    growth = next(i for i in store.anomalies() if i["anomaly_id"].startswith("PRJ-1008|*"))
    decomposition = growth["explanation"]["decomposition"][0]
    assert decomposition["total_change"] == growth["increase"]
    assert Decimal(decomposition["usage_change"]) > Decimal(growth["increase"]) * Decimal("0.9")


def test_running_again_finds_nothing_new_and_keeps_acknowledgements(gold_path, found):
    report, store = found
    first = store.anomalies()[0]["anomaly_id"]
    store.acknowledge_anomaly(first, "ada.admin", "known: migration month")
    executor = DuckDBExecutor(gold_path)
    try:
        again = detect(QueryService(executor), store, TODAY)
    finally:
        executor.close()
    assert again.found == report.found and again.new == []
    acknowledged = [i for i in store.anomalies() if i["anomaly_id"] == first][0]
    assert (
        acknowledged["status"] == "acknowledged"
        and acknowledged["note"] == "known: migration month"
    )


def test_users_see_and_acknowledge_only_anomalies_in_their_scope(gold_path, tmp_path):
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
    }
    with TestClient(create_served_app(env)) as client:
        runtime = client.app.state.runtime
        executor = DuckDBExecutor(gold_path)
        try:
            detect(QueryService(executor), runtime.store, TODAY)
        finally:
            executor.close()

        def login(user):
            token = client.post("/demo/login", json={"user_id": user}).json()["access_token"]
            return {"Authorization": f"Bearer {token}"}

        admin, owner = login("ada.admin"), login("omar.lim")  # omar sees PRJ-0102 only
        everything = client.get("/v1/anomalies", headers=admin).json()
        assert {i["project_id"] for i in everything} >= {"PRJ-0105", "PRJ-1008"}
        assert client.get("/v1/anomalies", headers=owner).json() == []
        target = everything[0]["anomaly_id"]
        from urllib.parse import quote

        path = f"/v1/anomalies/{quote(target, safe='')}/acknowledge"
        assert client.post(path, json={"note": "x"}, headers=owner).status_code == 404
        assert client.post(path, json={"note": "seen"}, headers=admin).status_code == 200
        assert target not in {
            i["anomaly_id"] for i in client.get("/v1/anomalies", headers=admin).json()
        }
        acknowledged = client.get("/v1/anomalies?status=acknowledged", headers=admin).json()
        assert acknowledged[0]["acknowledged_by"] == "ada.admin"
        assert client.get("/v1/anomalies?status=bogus", headers=admin).status_code == 422

        me = client.get("/v1/me", headers=owner).json()
        assert me == {"user_id": "omar.lim", "role": "manager", "is_admin": False,
                      "scope": {"all_data": False, "department_codes": [],
                                "project_ids": ["PRJ-0102"]}}  # fmt: skip
        assert client.get("/v1/me", headers=login("nora.new")).status_code == 403
