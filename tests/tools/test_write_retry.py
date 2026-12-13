"""P3: a write that times out is looked up by its action id before it is sent again.

Production scenario (source: project notes 5.3 / Q039): the ticketing system
throttles or times out. A read is retried with backoff. A write is not resent
blindly: the gateway asks ``get_ticket_status`` with the proposal id first, so a
ticket stored just before the timeout is reported as raised, and never raised twice.
"""

import pytest

from finops_agent.identity.seed import CLOUD_ENGINEER, DEPARTMENT_MANAGER
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import ENDING_PROJECT
from finops_agent.tools.gateway import Caller, ToolCall

ENDING = f"How can we save money on {ENDING_PROJECT.project_id}?"


@pytest.fixture
def waiting(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        token = runtime.token_for(CLOUD_ENGINEER)
        response = runtime.service.ask(token, ENDING)
        assert response.status == "waiting_for_review"
        yield runtime, token, response


def _ticket_calls(runtime, request_id):
    return [
        event["detail"]
        for event in runtime.store.audit_for(request_id)
        if event["event_type"] == "tool_call" and event["detail"]["tool"] == "create_ticket"
    ]


def _submit(runtime, token, response):
    return runtime.service.review(token, response.thread_id, {"action": "submit"})


def test_a_timeout_after_the_ticket_was_stored_reports_it_raised_once(waiting):
    runtime, token, response = waiting
    runtime.tickets.inject_fault("timeout_after_commit")
    done = _submit(runtime, token, response)
    [ticket] = runtime.tickets.all()
    assert runtime.tickets.write_attempts == 1  # the write was not sent again
    assert done.status == "completed"
    assert ticket.key in (done.answer or "")
    [call] = _ticket_calls(runtime, done.request_id)
    assert (call["status"], call["status_checks"], call["recovered_after"]) == ("ok", 1, "error")
    stored = runtime.store.get_proposal(response.proposals[0]["proposal_id"])
    assert (stored["status"], stored["ticket_key"]) == ("submitted", ticket.key)


def test_a_timeout_before_the_ticket_was_stored_is_retried_with_the_same_id(waiting):
    runtime, token, response = waiting
    runtime.tickets.inject_fault("timeout_before_commit")
    done = _submit(runtime, token, response)
    [ticket] = runtime.tickets.all()
    assert runtime.tickets.write_attempts == 2
    assert ticket.proposal_id == response.proposals[0]["proposal_id"]
    [call] = _ticket_calls(runtime, done.request_id)
    assert (call["status"], call["attempts"], call["status_checks"]) == ("ok", 2, 1)


def test_throttling_is_retried_with_backoff_and_still_raises_one_ticket(waiting):
    runtime, token, response = waiting
    runtime.tickets.inject_fault("throttled", times=2)
    done = _submit(runtime, token, response)
    assert len(runtime.tickets.all()) == 1
    [call] = _ticket_calls(runtime, done.request_id)
    assert (call["status"], call["attempts"], call["status_checks"]) == ("ok", 3, 2)


def test_when_every_attempt_fails_the_proposal_is_failed_and_no_ticket_exists(waiting):
    runtime, token, response = waiting
    runtime.tickets.inject_fault("throttled", times=5)
    done = _submit(runtime, token, response)
    assert runtime.tickets.all() == []
    [call] = _ticket_calls(runtime, done.request_id)
    assert (call["status"], call["attempts"], call["status_checks"]) == ("error", 3, 3)
    stored = runtime.store.get_proposal(response.proposals[0]["proposal_id"])
    assert stored["status"] == "failed"


def test_the_status_lookup_only_shows_a_ticket_to_the_person_who_raised_it(waiting):
    runtime, token, response = waiting
    _submit(runtime, token, response)
    proposal_id = response.proposals[0]["proposal_id"]
    lookup = ToolCall("c-1", "get_ticket_status", {"proposal_id": proposal_id})

    mine = runtime.gateway.call("ticketing", lookup, _caller(runtime, CLOUD_ENGINEER))
    theirs = runtime.gateway.call("ticketing", lookup, _caller(runtime, DEPARTMENT_MANAGER))
    assert mine.status == "ok" and mine.payload["ticket_key"] == runtime.tickets.all()[0].key
    assert theirs.status == "no_data"
    assert theirs.payload.get("ticket_key") is None


def test_no_model_role_may_call_the_status_lookup(waiting):
    runtime, *_ = waiting
    lookup = ToolCall("c-1", "get_ticket_status", {"proposal_id": "PRO-ANY0001"})
    for role in ("intake", "cost_analysis", "policy", "optimization"):
        outcome = runtime.gateway.call(role, lookup, _caller(runtime, CLOUD_ENGINEER))
        assert outcome.status == "tool_not_allowed"


def test_an_unknown_fault_name_is_rejected(waiting):
    runtime, *_ = waiting
    with pytest.raises(ValueError):
        runtime.tickets.inject_fault("disk_full")


def test_a_tracker_without_fault_injection_still_raises_tickets():
    """A tracker in front of a real ticketing system has only the three lookup/write methods."""
    import asyncio
    from types import SimpleNamespace

    from finops_agent.ticketing.mcp_server import build_ticketing_server
    from finops_agent.ticketing.tracker import TicketTracker

    class RealSystemTracker:
        def __init__(self):
            self._inner = TicketTracker()

        def create_or_get(self, **fields):
            return self._inner.create_or_get(**fields)

        def by_proposal(self, proposal_id):
            return self._inner.by_proposal(proposal_id)

        def all(self):
            return self._inner.all()

    scope = SimpleNamespace(allows_project=lambda project, department: True)
    authenticator = SimpleNamespace(
        principal=lambda token: SimpleNamespace(user_id="u-1", scope=scope)
    )
    server = build_ticketing_server(RealSystemTracker(), authenticator)
    arguments = {
        "proposal_id": "PRO-TEST0001",
        "project_id": "PRJ-0103",
        "department_code": "NCH-DIGI",
        "summary": "Delete an idle volume",
        "assignee": "owner@example.test",
        "description": {},
    }
    from mcp.shared.memory import create_connected_server_and_client_session

    async def call():
        async with create_connected_server_and_client_session(server) as session:
            return await session.call_tool("create_ticket", arguments)

    result = asyncio.run(call())
    assert not result.isError
    assert (result.structuredContent["status"], result.structuredContent["ticket_key"]) == (
        "ok",
        "OPS-1",
    )


def _caller(runtime, user):
    return Caller(access_token=runtime.token_for(user), user_id=user.user_id, request_id="req-p3")
