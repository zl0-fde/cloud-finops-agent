"""The start-up module: settings from the environment, and the app it serves."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from finops_agent.api.serve import (
    DEFAULT_AS_OF,
    ServeSettings,
    create_served_app,
    ensure_gold,
)
from finops_agent.synthetic.gold import GOLD_MODEL_VERSION, gold_version

JULY = "How much did PRJ-0102 spend in July 2025?"


def test_with_nothing_set_the_offline_stack_is_served_from_sqlite_files():
    settings = ServeSettings.from_env({})
    assert (settings.host, settings.port) == ("127.0.0.1", 8000)
    assert settings.as_of == DEFAULT_AS_OF == "2026-06-22"
    assert settings.store_url == "build/finops.db"
    assert Path(settings.checkpoint_url) == Path("build/checkpoints.sqlite")
    assert Path(settings.memory_url) == Path("build/memory.sqlite")
    assert settings.demo_login is False


def test_one_postgres_url_carries_the_tables_the_checkpoints_and_the_memory():
    settings = ServeSettings.from_env(
        {
            "FINOPS_STORE_URL": "postgresql://finops@db:5432/finops",
            "FINOPS_AS_OF": "system",
            "FINOPS_DEMO_LOGIN": "1",
            "FINOPS_HOST": "0.0.0.0",
            "FINOPS_PORT": "9000",
        }
    )
    # None means "the same database as the store" to open_persistence.
    assert settings.checkpoint_url is None and settings.memory_url is None
    assert settings.as_of is None  # the real clock
    assert settings.demo_login and (settings.host, settings.port) == ("0.0.0.0", 9000)


def test_ensure_gold_builds_a_missing_file_and_refuses_a_clashing_name(tmp_path):
    path = ensure_gold(tmp_path / "data" / "small.duckdb")
    assert gold_version(path) == GOLD_MODEL_VERSION
    stamp = path.stat().st_mtime_ns
    assert ensure_gold(path).stat().st_mtime_ns == stamp  # current: left alone
    with pytest.raises(ValueError, match="cannot be named"):
        ensure_gold(tmp_path / "gold.duckdb")


@pytest.fixture(scope="module")
def served(gold_path, tmp_path_factory):
    folder = tmp_path_factory.mktemp("served")
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(folder / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
    }
    with TestClient(create_served_app(env)) as client:
        yield client, folder


def login(client, user_id: str) -> dict[str, str]:
    body = client.post("/demo/login", json={"user_id": user_id}).json()
    return {"Authorization": f"Bearer {body['access_token']}"}


def test_demo_login_gives_a_token_only_for_a_preset_user(served):
    client, _ = served
    users = client.get("/demo/users").json()
    assert {"user_id": "omar.lim", "note": "Owner of project PRJ-0102"} in users
    assert client.post("/demo/login", json={"user_id": "root"}).status_code == 404
    # No way to ask for a role, a group or a scope.
    extra = client.post("/demo/login", json={"user_id": "omar.lim", "groups": ["grp-finops-admin"]})
    assert extra.status_code == 422

    answer = client.post(
        "/v1/questions", json={"question": JULY}, headers=login(client, "omar.lim")
    )
    assert answer.json()["outcome"] == "answered" and "SGD 84,000.00" in answer.json()["answer"]
    denied = client.post(
        "/v1/questions", json={"question": JULY}, headers=login(client, "nora.new")
    )
    assert denied.json()["status"] == "denied"


def test_demo_login_is_absent_unless_switched_on(gold_path, tmp_path):
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),  # API only, whatever is built locally
    }
    with TestClient(create_served_app(env)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/demo/users").status_code == 404
        assert client.post("/demo/login", json={"user_id": "omar.lim"}).status_code == 404


def test_the_served_app_keeps_its_state_in_files_next_to_the_store(served):
    client, folder = served
    client.post("/v1/questions", json={"question": JULY}, headers=login(client, "omar.lim"))
    assert {"finops.db", "checkpoints.sqlite", "memory.sqlite"} <= {
        path.name for path in folder.iterdir()
    }


def test_memory_endpoints_act_on_the_callers_own_memory_only(served):
    client, _ = served
    omar, mei = login(client, "omar.lim"), login(client, "mei.wong")
    assert client.get("/v1/memory").status_code == 401

    saved = client.put(
        "/v1/memory/preferences",
        json={"default_project_id": "PRJ-0102", "default_cost_basis": "billed_cost"},
        headers=omar,
    )
    assert saved.status_code == 200
    assert saved.json()["preferences"] == {
        "default_project_id": "PRJ-0102",
        "default_cost_basis": "billed_cost",
    }
    # Another user sees nothing of it, and cannot name a user to read.
    assert client.get("/v1/memory", headers=mei).json()["preferences"] == {
        "default_project_id": None,
        "default_cost_basis": None,
    }
    assert (
        client.get("/v1/memory?user_id=omar.lim", headers=mei).json()["preferences"][
            "default_project_id"
        ]
        is None
    )
    forbidden = client.put(
        "/v1/memory/preferences", json={"default_project_id": "PRJ-0102"}, headers=mei
    )
    assert forbidden.status_code == 422 and "not found" in forbidden.json()["detail"]
    unknown_field = client.put("/v1/memory/preferences", json={"user_id": "omar.lim"}, headers=mei)
    assert unknown_field.status_code == 422
    no_grants = client.put(
        "/v1/memory/preferences",
        json={"default_project_id": "PRJ-0102"},
        headers=login(client, "nora.new"),
    )
    assert no_grants.status_code == 403

    # The saved default basis is applied when a question names none.
    asked = client.post(
        "/v1/questions", json={"question": "Show PRJ-0102 for July 2025 in total"}, headers=omar
    ).json()
    assert (asked["params"]["cost_basis"], asked["params"]["basis_source"]) == (
        "billed_cost",
        "user_default",
    )

    assert client.delete("/v1/memory", headers=omar).json() == {
        "preferences": {"default_project_id": None, "default_cost_basis": None},
        "frequent_topics": None,
    }


def test_the_built_ui_is_served_at_the_root_without_hiding_the_api(gold_path, tmp_path):
    web = tmp_path / "dist"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<div id=root></div>", encoding="utf-8")
    (web / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_WEB_DIR": str(web),
    }
    with TestClient(create_served_app(env)) as client:
        assert "id=root" in client.get("/").text
        assert client.get("/assets/app.js").status_code == 200
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.post("/v1/questions", json={"question": JULY}).status_code == 401
    assert ServeSettings.from_env({"FINOPS_WEB_DIR": str(tmp_path / "missing")}).web_dir is None


def test_real_data_mode_never_builds_synthetic_gold(tmp_path):
    settings = ServeSettings.from_env({"FINOPS_GOLD_SYNTHETIC": "0"})
    assert settings.synthetic_gold is False
    assert ServeSettings.from_env({}).synthetic_gold is True
    missing = tmp_path / "gold" / "finops.duckdb"
    with pytest.raises(FileNotFoundError, match="finops_agent.ingestion"):
        ensure_gold(missing, synthetic=False)
    assert not missing.exists()
