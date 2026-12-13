"""The new HTTP API, over FastAPI's in-process test client (no network)."""

import json

import pytest
from fastapi.testclient import TestClient

from finops_agent.api.app import create_app
from finops_agent.identity.seed import ADMIN, CLOUD_ENGINEER, DEPARTMENT_MANAGER, PROJECT_OWNER
from finops_agent.identity.tokens import LocalIssuer
from finops_agent.runtime.local import build_local_runtime

JULY = "How much did PRJ-0102 spend in July 2025?"


@pytest.fixture(scope="module")
def api(gold_path):
    holder = {}

    def factory():
        holder["runtime"] = build_local_runtime(gold_path, as_of="2026-06-22")
        return holder["runtime"]

    with TestClient(create_app(factory)) as client:
        runtime = holder["runtime"]

        def auth(user):
            return {"Authorization": f"Bearer {runtime.token_for(user)}"}

        yield client, auth


def test_health_needs_no_token_and_everything_else_does(api):
    client, _ = api
    assert client.get("/healthz").json() == {"status": "ok"}
    for method, path in [
        ("get", "/v1/versions"),
        ("post", "/v1/questions"),
        ("get", "/v1/tasks/req-1"),
        ("post", "/v1/threads/t1/reply"),
    ]:
        if method == "get":
            response = client.get(path)
        else:
            response = client.post(path, json={"question": "x", "text": "x"})
        assert response.status_code in (401, 422), path
    missing = client.post("/v1/questions", json={"question": JULY})
    assert missing.status_code == 401 and missing.headers["www-authenticate"] == "Bearer"
    forged = LocalIssuer().issue(ADMIN.user_id, ADMIN.groups)
    bad = client.post(
        "/v1/questions", json={"question": JULY}, headers={"Authorization": f"Bearer {forged}"}
    )
    assert bad.status_code == 401


def test_a_question_returns_the_answer_with_trace_usage_and_versions(api):
    client, auth = api
    body = client.post("/v1/questions", json={"question": JULY}, headers=auth(PROJECT_OWNER)).json()
    assert (body["status"], body["outcome"]) == ("completed", "answered")
    assert "SGD 84,000.00" in body["answer"]
    assert body["trace_id"] and body["versions"]["bundle_id"].startswith("vb-")
    assert body["usage"]["tool_calls"] == 2
    versions = client.get("/v1/versions", headers=auth(PROJECT_OWNER)).json()
    assert versions["bundle_id"] == body["versions"]["bundle_id"]


def test_request_bodies_forbid_extra_fields(api):
    client, auth = api
    response = client.post(
        "/v1/questions",
        json={"question": JULY, "user_id": "ada.admin", "scope": "all"},
        headers=auth(DEPARTMENT_MANAGER),
    )
    assert response.status_code == 422


def test_streaming_sends_progress_then_the_result(api):
    client, auth = api
    with client.stream(
        "POST", "/v1/questions/stream", json={"question": JULY}, headers=auth(PROJECT_OWNER)
    ) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        text = "".join(response.iter_text())
    events = [block for block in text.split("\n\n") if block]
    kinds = [block.split("\n")[0].removeprefix("event: ") for block in events]
    assert kinds[-1] == "result" and set(kinds[:-1]) == {"progress"}
    nodes = [json.loads(block.split("data: ", 1)[1])["node"] for block in events[:-1]]
    assert nodes[0] == "authenticate" and nodes[-1] == "audit"
    result = json.loads(events[-1].split("data: ", 1)[1])
    assert result["outcome"] == "answered"
    forged = LocalIssuer().issue(ADMIN.user_id, ADMIN.groups)
    denied = client.post(
        "/v1/questions/stream",
        json={"question": JULY},
        headers={"Authorization": f"Bearer {forged}"},
    )
    assert denied.status_code == 401


def test_clarification_and_review_resume_over_http(api):
    client, auth = api
    headers = auth(PROJECT_OWNER)
    waiting = client.post(
        "/v1/questions", json={"question": "How much did PRJ-0102 cost?"}, headers=headers
    ).json()
    assert waiting["status"] == "waiting_for_input"
    path = f"/v1/threads/{waiting['thread_id']}"
    resumed = client.post(f"{path}/reply", json={"text": "July 2025"}, headers=headers).json()
    assert resumed["outcome"] == "answered"
    again = client.post(f"{path}/reply", json={"text": "July 2025"}, headers=headers)
    assert again.status_code == 409

    engineer = auth(CLOUD_ENGINEER)
    drafts = client.post(
        "/v1/questions", json={"question": "How can we save money on PRJ-0103?"}, headers=engineer
    ).json()
    assert drafts["status"] == "waiting_for_review" and drafts["proposals"]
    done = client.post(
        f"/v1/threads/{drafts['thread_id']}/review", json={"action": "submit"}, headers=engineer
    ).json()
    assert done["review"]["results"][0]["ticket_key"].startswith("OPS-")


def test_tasks_are_readable_by_their_owner_and_admins_only(api):
    client, auth = api
    body = client.post("/v1/questions", json={"question": JULY}, headers=auth(PROJECT_OWNER)).json()
    path = f"/v1/tasks/{body['request_id']}"
    assert client.get(path, headers=auth(PROJECT_OWNER)).status_code == 200
    assert client.get(path, headers=auth(ADMIN)).json()["audit"]
    assert client.get(path, headers=auth(DEPARTMENT_MANAGER)).status_code == 404
