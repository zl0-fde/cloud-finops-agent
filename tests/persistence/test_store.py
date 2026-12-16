import pytest

from finops_agent.persistence.store import Store, create_store_engine, redact


def test_redact_removes_secret_looking_fields_at_any_depth():
    cleaned = redact(
        {
            "tool": "query_cost",
            "access_token": "eyJ...",
            "nested": [{"Authorization": "Bearer x", "api_key": "k", "metric": "billed_cost"}],
        }
    )
    assert cleaned == {
        "tool": "query_cost",
        "access_token": "[redacted]",
        "nested": [
            {"Authorization": "[redacted]", "api_key": "[redacted]", "metric": "billed_cost"}
        ],
    }


def test_task_is_created_then_updated():
    store = Store()
    common = {"request_id": "req-1", "thread_id": "t-1", "user_id": "u-1", "question": "How much?"}
    store.save_task(status="running", **common)
    created = store.get_task("req-1")
    store.save_task(status="completed", answer="SGD 1.00", intent="simple_lookup", **common)
    task = store.get_task("req-1")
    assert (task["status"], task["answer"], task["intent"]) == (
        "completed",
        "SGD 1.00",
        "simple_lookup",
    )
    assert task["created_at"] == created["created_at"]
    assert store.latest_task_for_thread("t-1")["request_id"] == "req-1"
    assert store.get_task("req-missing") is None


def test_evidence_and_audit_are_kept_per_request():
    store = Store()
    store.save_evidence("req-1", "fact", [{"fact_id": "fact-a-01", "value": "84000.00"}])
    store.save_evidence("req-1", "fact", [{"fact_id": "fact-a-02", "value": "117000.00"}])
    assert [item["ref_id"] for item in store.evidence_for("req-1")] == ["fact-a-02"]
    store.audit("req-1", "u-1", "cost_analysis", "tool_call", {"tool": "query_cost", "token": "x"})
    store.audit("req-2", "u-2", "workflow", "request_received", {})
    (event,) = store.audit_for("req-1")
    assert event["detail"] == {"tool": "query_cost", "token": "[redacted]"}
    assert event["actor"] == "cost_analysis"


def test_file_database_survives_a_restart(tmp_path):
    path = tmp_path / "state" / "finops.sqlite"
    first = Store(create_store_engine(path))
    first.grant("user", "u-1", role="manager", project_ids=("PRJ-0101",))
    first.engine.dispose()

    second = Store(create_store_engine(path))
    (grant,) = second.grants_for("u-1", ())
    assert grant["project_ids"] == ("PRJ-0101",)


def test_seeding_the_same_grants_at_every_start_does_not_pile_them_up(tmp_path):
    from finops_agent.identity.seed import seed_access
    from finops_agent.persistence.store import access_grants

    path = tmp_path / "finops.sqlite"
    counts = []
    for _ in range(3):  # three starts of the service on one database
        store = Store(create_store_engine(path))
        seed_access(store)
        with store.engine.connect() as connection:
            counts.append(len(connection.execute(access_grants.select()).all()))
        store.engine.dispose()
    assert counts == [5, 5, 5]

    store = Store(create_store_engine(path))
    # A grant that differs in any field is a different grant.
    store.grant("group", "grp-finance-nch", role="finance_analyst", department_codes=("RGH-CLIN",))
    assert len(store.grants_for("x", ("grp-finance-nch",))) == 2


def test_revoke_removes_every_grant_of_one_subject_only():
    store = Store()
    store.grant("user", "u-1", role="manager", project_ids=("PRJ-0101",))
    store.grant("user", "u-1", role="manager", department_codes=("RGH-CLIN",))
    store.grant("group", "u-1", role="admin", all_data=True)  # a group that shares the name
    assert store.revoke("user", "u-1") == 2
    assert store.grants_for("u-1", ()) == []
    assert len(store.grants_for("nobody", ("u-1",))) == 1
    with pytest.raises(ValueError):
        store.revoke("role", "x")


def test_a_database_from_before_the_project_column_is_upgraded_in_place(tmp_path):
    from sqlalchemy import inspect, text

    engine = create_store_engine(tmp_path / "old.sqlite")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE tasks (request_id VARCHAR(64) PRIMARY KEY, thread_id VARCHAR(64) "
                "NOT NULL, user_id VARCHAR(128) NOT NULL, status VARCHAR(32) NOT NULL, intent "
                "VARCHAR(32), question TEXT NOT NULL, answer TEXT, versions TEXT NOT NULL, "
                "created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO tasks VALUES ('req-old', 't', 'u-1', 'completed', 'simple_lookup', "
                "'q', 'a', '{}', '2026-06-01T00:00:00.000+00:00', '2026-06-01T00:00:00.000+00:00')"
            )
        )
    store = Store(engine)
    assert "project_id" in {column["name"] for column in inspect(engine).get_columns("tasks")}
    assert store.get_task("req-old")["project_id"] is None
    store.save_task(request_id="req-new", thread_id="t", user_id="u-1", status="completed",
                    question="q2", project_id="PRJ-0101")  # fmt: skip
    assert store.get_task("req-new")["project_id"] == "PRJ-0101"


def test_questions_since_returns_each_users_questions_without_answers():
    store = Store()
    store.save_task(request_id="r1", thread_id="t", user_id="u-1", status="completed",
                    question="first", intent="simple_lookup", answer="SGD 1.00",
                    project_id="PRJ-0101")  # fmt: skip
    store.save_task(request_id="r2", thread_id="t", user_id="u-2", status="completed",
                    question="second", intent="cost_change")  # fmt: skip
    found = store.questions_since("2000-01-01")
    assert set(found) == {"u-1", "u-2"}
    (question,) = found["u-1"]
    assert set(question) == {"question", "intent", "project_id", "asked_at"}
    assert (question["question"], question["project_id"]) == ("first", "PRJ-0101")
    assert store.questions_since("2999-01-01") == {}
    assert store.questions_since("2000-01-01", "2000-01-02") == {}
