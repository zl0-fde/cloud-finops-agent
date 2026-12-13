"""DynamoStore keeps Store's behaviour, survives a restart, and builds correct DynamoDB calls."""

from __future__ import annotations

import pytest

from finops_agent.persistence.dynamodb import DynamoKV, DynamoStore, MemoryKV, dynamo_store_from_env
from finops_agent.persistence.store import Store


@pytest.fixture(params=["sql", "dynamo"])
def store(request):
    return Store() if request.param == "sql" else DynamoStore(MemoryKV())


DRAFT = {"proposal_id": "PRO-1", "recommendation_id": "REC-1", "saving": "606.60"}


# ---------------------------------------------------------- same behaviour as Store


def test_task_is_created_then_updated(store):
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
    assert task["created_at"] == created["created_at"] and task["versions"] == {}
    assert store.latest_task_for_thread("t-1")["request_id"] == "req-1"
    assert store.get_task("req-missing") is None and store.latest_task_for_thread("t-x") is None


def test_latest_task_is_the_newest(store):
    store.save_task(request_id="req-a", thread_id="t-1", user_id="u", status="done", question="q")
    store.save_task(request_id="req-b", thread_id="t-1", user_id="u", status="done", question="q")
    assert store.latest_task_for_thread("t-1")["request_id"] == "req-b"


def test_evidence_and_audit_are_kept_per_request(store):
    store.save_evidence("req-1", "fact", [{"fact_id": "fact-a-01", "value": "84000.00"}])
    store.save_evidence("req-1", "document", [{"ref_id": "POL-1@1.0#001"}])
    store.save_evidence("req-1", "fact", [{"fact_id": "fact-a-02", "value": "117000.00"}])
    assert sorted(item["ref_id"] for item in store.evidence_for("req-1")) == [
        "POL-1@1.0#001",
        "fact-a-02",
    ]
    store.audit("req-1", "u-1", "cost_analysis", "tool_call", {"tool": "query_cost", "token": "x"})
    store.audit("req-1", "u-1", "workflow", "completed", {})
    store.audit("req-2", "u-2", "workflow", "request_received", {})
    events = store.audit_for("req-1")
    assert [e["event_type"] for e in events] == ["tool_call", "completed"]  # insertion order
    assert events[0]["detail"] == {"tool": "query_cost", "token": "[redacted]"}


def test_grants_and_settings(store):
    store.grant("user", "u-1", role="manager", project_ids=("PRJ-0101",))
    store.grant("group", "g-1", all_data=True)
    store.set_default_cost_basis("u-1", "billed_cost")
    rows = store.grants_for("u-1", ("g-1",))
    assert [(r["subject_type"], r["all_data"], r["project_ids"]) for r in rows] == [
        ("user", False, ("PRJ-0101",)),
        ("group", True, ()),
    ]
    assert (
        store.default_cost_basis("u-1") == "billed_cost" and store.default_cost_basis("u-2") is None
    )
    with pytest.raises(ValueError):
        store.grant("role", "x")


def test_proposal_lifecycle(store):
    stored = store.save_proposal(DRAFT, request_id="req-1", thread_id="t-1", user_id="u-1")
    assert (stored["status"], stored["draft"], stored["edits"]) == ("draft", DRAFT, [])
    store.update_proposal("PRO-1", edit={"by": "u-1", "scope": "after export", "api_key": "k"})
    store.update_proposal("PRO-1", status="submitted", ticket_key="OPS-1")
    again = store.save_proposal(
        {**DRAFT, "saving": "1.00"}, request_id="req-2", thread_id="t-2", user_id="u-1"
    )
    # A submitted proposal keeps its status, ticket and draft when seen again.
    assert (again["status"], again["ticket_key"], again["draft"]["saving"]) == (
        "submitted",
        "OPS-1",
        "606.60",
    )
    assert (
        again["edits"][0]["api_key"] == "[redacted]"
        and again["edits"][0]["scope"] == "after export"
    )
    assert [p["proposal_id"] for p in store.proposals_for("req-1")] == ["PRO-1"]
    with pytest.raises(KeyError):
        store.update_proposal("PRO-missing", status="submitted")


def test_a_discarded_proposal_becomes_a_draft_again(store):
    store.save_proposal(DRAFT, request_id="req-1", thread_id="t-1", user_id="u-1")
    store.update_proposal("PRO-1", status="discarded")
    again = store.save_proposal(DRAFT, request_id="req-3", thread_id="t-3", user_id="u-1")
    assert again["status"] == "draft" and again["request_id"] == "req-3"
    assert [p["proposal_id"] for p in store.proposals_for("req-3")] == ["PRO-1"]


# ------------------------------------------------------------- DynamoDB specifics


def test_records_survive_a_new_process_on_the_same_table():
    table = MemoryKV()
    first = DynamoStore(table)
    first.save_proposal(DRAFT, request_id="req-1", thread_id="t-1", user_id="u-1")
    first.audit("req-1", "u-1", "workflow", "proposal_drafted", {})
    second = DynamoStore(table)  # a new microVM, same table
    second.update_proposal("PRO-1", status="submitted", ticket_key="OPS-1")
    assert second.get_proposal("PRO-1")["ticket_key"] == "OPS-1"
    assert [e["event_type"] for e in second.audit_for("req-1")] == ["proposal_drafted"]


def test_seeding_the_same_grants_on_every_cold_start_does_not_duplicate_them():
    table = MemoryKV()
    for _ in range(3):
        DynamoStore(table).grant("group", "g-1", role="analyst", department_codes=("RGH",))
    assert len(DynamoStore(table).grants_for("nobody", ("g-1",))) == 1


def test_from_env():
    assert dynamo_store_from_env({}) is None
    assert dynamo_store_from_env({"FINOPS_DYNAMODB_TABLE": "  "}) is None


# ------------------------------------------ DynamoKV builds the right boto3 calls


class FakeTable:
    """Evaluates the boto3 condition objects DynamoKV builds, and pages results."""

    def __init__(self, page_size: int = 2) -> None:
        self.items: dict[tuple[str, str], dict] = {}
        self.page_size = page_size
        self.calls: list[dict] = []

    def put_item(self, Item):
        assert all(value is not None for value in Item.values())
        self.items[(Item["pk"], Item["sk"])] = dict(Item)

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": dict(item)} if item else {}

    def delete_item(self, Key):
        self.items.pop((Key["pk"], Key["sk"]), None)

    @staticmethod
    def _match(condition, item) -> bool:
        expression = condition.get_expression()
        operator, values = expression["operator"], expression["values"]
        if operator == "AND":
            return all(FakeTable._match(part, item) for part in values)
        name, value = values[0].name, values[1]
        if operator == "=":
            return item.get(name) == value
        if operator == "begins_with":
            return str(item.get(name, "")).startswith(value)
        raise AssertionError(f"unexpected operator {operator}")

    def query(
        self, KeyConditionExpression, IndexName=None, ConsistentRead=False, ExclusiveStartKey=None
    ):
        self.calls.append({"index": IndexName, "consistent": ConsistentRead})
        sort_key = "gsi1sk" if IndexName == "gsi1" else "sk"
        found = sorted(
            (i for i in self.items.values() if self._match(KeyConditionExpression, i)),
            key=lambda i: i[sort_key],
        )
        start = ExclusiveStartKey["offset"] if ExclusiveStartKey else 0
        page = found[start : start + self.page_size]
        result = {"Items": [dict(i) for i in page]}
        if start + self.page_size < len(found):
            result["LastEvaluatedKey"] = {"offset": start + self.page_size}
        return result


class FakeResource:
    def __init__(self, table):
        self.table = table

    def Table(self, name):
        assert name == "finops-records"
        return self.table


def test_dynamo_kv_against_a_fake_table_with_paging():
    table = FakeTable(page_size=2)
    store = DynamoStore(DynamoKV("finops-records", client=FakeResource(table)))
    for n in range(5):
        store.audit("req-1", "u-1", "workflow", f"event-{n}", {})
    store.save_evidence("req-1", "fact", [{"fact_id": "fact-1"}])
    assert [e["event_type"] for e in store.audit_for("req-1")] == [f"event-{n}" for n in range(5)]
    assert [e["ref_id"] for e in store.evidence_for("req-1")] == [
        "fact-1"
    ]  # prefix keeps them apart
    store.save_proposal(DRAFT, request_id="req-1", thread_id="t-1", user_id="u-1")
    store.save_task(request_id="req-1", thread_id="t-1", user_id="u-1", status="done", question="q")
    assert store.latest_task_for_thread("t-1")["request_id"] == "req-1"
    assert [p["proposal_id"] for p in store.proposals_for("req-1")] == ["PRO-1"]
    # ticket_key is None on a new draft: it must not be written as a null attribute.
    assert "ticket_key" not in table.items[("PROPOSAL#PRO-1", "PROPOSAL")]
    assert any(call["index"] == "gsi1" for call in table.calls)
    assert all(call["consistent"] for call in table.calls if call["index"] is None)
