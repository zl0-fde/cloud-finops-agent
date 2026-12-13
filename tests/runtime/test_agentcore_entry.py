"""Contract of the hosted-runtime entry adapter, tested without the hosting SDK."""

import pytest

from finops_agent.identity.seed import CLOUD_ENGINEER, PROJECT_OWNER
from finops_agent.identity.tokens import LocalIssuer
from finops_agent.runtime.agentcore_entry import AgentCoreEntry
from finops_agent.runtime.local import build_local_runtime


@pytest.fixture(scope="module")
def entry(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        yield AgentCoreEntry(runtime.service), runtime


def headers(runtime, user):
    return {"authorization": f"Bearer {runtime.token_for(user)}"}


def test_ask_returns_the_service_response(entry):
    adapter, runtime = entry
    result = adapter.invoke(
        {"question": "How much did PRJ-0102 spend in July 2025?"},
        headers(runtime, PROJECT_OWNER),
        "session-1",
    )
    assert result["ok"] is True
    assert result["response"]["thread_id"] == "session-1"
    assert result["response"]["outcome"] == "answered"


def test_the_session_id_carries_a_clarification_and_a_review(entry):
    adapter, runtime = entry
    owner = headers(runtime, PROJECT_OWNER)
    waiting = adapter.invoke({"question": "How much did PRJ-0102 cost?"}, owner, "session-2")
    assert waiting["response"]["status"] == "waiting_for_input"
    resumed = adapter.invoke({"action": "reply", "text": "July 2025"}, owner, "session-2")
    assert resumed["response"]["outcome"] == "answered"

    engineer = headers(runtime, CLOUD_ENGINEER)
    adapter.invoke({"question": "How can we save money on PRJ-0103?"}, engineer, "session-3")
    reviewed = adapter.invoke(
        {"action": "review", "decision": {"action": "discard"}}, engineer, "session-3"
    )
    assert reviewed["response"]["review"]["action"] == "discard"


@pytest.mark.parametrize(
    ("payload", "auth", "session", "code"),
    [
        ({"question": "x y z"}, None, "s", "unauthenticated"),
        ({"question": "x y z"}, "forged", "s", "unauthenticated"),
        ({"question": "x y z", "user_id": "ada.admin"}, "valid", "s", "invalid_request"),
        ({"action": "delete"}, "valid", "s", "invalid_request"),
        ({"action": "reply", "text": "July"}, "valid", None, "invalid_request"),
        ({"action": "reply", "text": "July"}, "valid", "never-started", "nothing_to_resume"),
        ({"action": "ask"}, "valid", "s", "invalid_request"),
    ],
)
def test_bad_invocations_return_an_error_code(entry, payload, auth, session, code):
    adapter, runtime = entry
    if auth == "valid":
        sent = headers(runtime, PROJECT_OWNER)
    elif auth == "forged":
        sent = {"Authorization": f"Bearer {LocalIssuer().issue('ada.admin', ())}"}
    else:
        sent = {}
    result = adapter.invoke(payload, sent, session)
    assert (result["ok"], result["error"]["code"]) == (False, code)
