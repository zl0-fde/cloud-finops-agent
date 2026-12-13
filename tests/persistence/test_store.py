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
    first.set_default_cost_basis("u-1", "billed_cost")
    first.engine.dispose()

    second = Store(create_store_engine(path))
    assert second.default_cost_basis("u-1") == "billed_cost"
    assert second.default_cost_basis("u-2") is None
    (grant,) = second.grants_for("u-1", ())
    assert grant["project_ids"] == ("PRJ-0101",)
