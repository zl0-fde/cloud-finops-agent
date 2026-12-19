"""Proposal drafts, human review and the ticket: nothing is raised until a person submits."""

from decimal import Decimal

import pytest

from finops_agent.identity.seed import CLOUD_ENGINEER, DEPARTMENT_MANAGER
from finops_agent.persistence.store import access_grants
from finops_agent.runtime.local import build_local_runtime
from finops_agent.runtime.service import NothingToResume
from finops_agent.synthetic.gold import to_sgd
from finops_agent.synthetic.scenarios import CRITICAL_RESOURCE, ENDING_PROJECT

ENDING = f"How can we save money on {ENDING_PROJECT.project_id}?"


@pytest.fixture
def runtime(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as local:
        yield local


@pytest.fixture
def waiting(runtime):
    token = runtime.token_for(CLOUD_ENGINEER)
    response = runtime.service.ask(token, ENDING)
    return runtime, token, response


def test_a_proposable_candidate_becomes_a_draft_and_the_thread_waits(waiting):
    runtime, _, response = waiting
    assert (response.status, response.outcome) == ("waiting_for_review", "answered")
    assert response.answer and "REC-0103-IDLE" in response.answer  # the checked answer is shown
    [draft] = response.proposals
    assert draft["recommendation_id"] == "REC-0103-IDLE"  # the not-applicable one has no draft
    # Everything the procedure asks a draft to contain.
    assert draft["current_configuration"] == "18 TB gp3, unattached for 45 days"
    assert draft["vendor_source"] == "aws_cost_optimization_hub"
    # The vendor's USD 450.00 estimate, converted in Gold at the month it was generated.
    expected = to_sgd(Decimal("450.00"), "USD", "2026-06")
    assert (draft["estimated_net_monthly_saving"], draft["currency"]) == (str(expected), "SGD")
    assert "Amounts are in SGD" in response.answer  # the conversion is disclosed
    assert draft["saving_basis"] == "amortized basis (effective cost)"
    assert draft["assumptions"] and draft["fact_ids"]
    assert {ref["citation"] for ref in draft["policy_references"]} == {"POL-OPS-005 v1.1"}
    assert draft["approvers"] == ["project owner"]
    assert draft["preconditions"] == ["take a snapshot first and keep it for 30 days"]
    assert draft["risks"] and "snapshot" in draft["rollback"]
    assert runtime.tickets.all() == []  # nothing is raised before review
    stored = runtime.store.get_proposal(draft["proposal_id"])
    assert stored["status"] == "draft"


def test_submitting_raises_one_ticket_for_the_reviewer(waiting):
    runtime, token, response = waiting
    done = runtime.service.review(token, response.thread_id, {"action": "submit"})
    assert (done.status, done.review["action"]) == ("completed", "submit")
    [ticket] = runtime.tickets.all()
    assert (ticket.key, ticket.reporter, ticket.assignee) == (
        "OPS-1",
        "ravi.kumar",
        "project owner",
    )
    assert "submitted as ticket OPS-1, assigned to project owner" in done.answer
    proposal_id = response.proposals[0]["proposal_id"]
    assert runtime.store.get_proposal(proposal_id)["ticket_key"] == "OPS-1"
    calls = [call for call in done.tool_calls if call["agent"] == "ticketing"]
    assert [(call["tool"], call["status"]) for call in calls] == [("create_ticket", "ok")]


def test_the_same_proposal_never_gets_a_second_ticket(waiting):
    runtime, token, response = waiting
    runtime.service.review(token, response.thread_id, {"action": "submit"})
    again = runtime.service.ask(token, ENDING)
    assert again.status == "completed"  # nothing left to review
    assert "is ticket OPS-1; no new draft was made" in again.answer
    assert len(runtime.tickets.all()) == 1
    # Even a direct second call with the same proposal id returns the first ticket.
    from finops_agent.contracts.proposal import ProposalDraft
    from finops_agent.graph.proposals import ticket_arguments
    from finops_agent.tools.gateway import Caller, ToolCall

    draft = ProposalDraft.model_validate(response.proposals[0])
    outcome = runtime.gateway.call(
        "ticketing",
        ToolCall("c-dup", "create_ticket", ticket_arguments(draft)),
        Caller(token, CLOUD_ENGINEER.user_id, "req-dup"),
    )
    assert (outcome.payload["ticket_key"], outcome.payload["duplicate"]) == ("OPS-1", True)
    assert len(runtime.tickets.all()) == 1


def test_edits_are_applied_and_kept_but_figures_cannot_be_edited(waiting):
    runtime, token, response = waiting
    proposal_id = response.proposals[0]["proposal_id"]
    rejected = runtime.service.review(
        token,
        response.thread_id,
        {"action": "submit", "edits": {proposal_id: {"estimated_net_monthly_saving": "9999"}}},
    )
    assert rejected.review["status"] == "invalid"
    assert runtime.tickets.all() == []


def test_a_reviewer_edit_is_recorded_with_who_made_it(waiting):
    runtime, token, response = waiting
    proposal_id = response.proposals[0]["proposal_id"]
    done = runtime.service.review(
        token,
        response.thread_id,
        {
            "action": "submit",
            "edits": {proposal_id: {"scope": "only after the July export", "note": "export first"}},
        },
    )
    assert done.proposals[0]["scope"] == "only after the July export"
    [edit] = runtime.store.get_proposal(proposal_id)["edits"]
    assert edit["by"] == "ravi.kumar" and edit["note"] == "export first"
    assert edit["changes"]["scope"]["to"] == "only after the July export"
    assert "only after the July export" in runtime.tickets.all()[0].description


def test_discarding_raises_no_ticket(waiting):
    runtime, token, response = waiting
    done = runtime.service.review(token, response.thread_id, {"action": "discard"})
    assert "was discarded; no ticket was raised" in done.answer
    assert runtime.tickets.all() == []
    assert runtime.store.get_proposal(response.proposals[0]["proposal_id"])["status"] == "discarded"


def test_unknown_drafts_are_rejected(waiting):
    runtime, token, response = waiting
    done = runtime.service.review(
        token, response.thread_id, {"action": "submit", "proposal_ids": ["PRO-NOT-MINE"]}
    )
    assert done.review["status"] == "invalid"
    assert "PRO-NOT-MINE" in done.review["message"]
    assert runtime.tickets.all() == []


def test_access_is_checked_again_before_the_ticket(waiting):
    runtime, token, response = waiting
    with runtime.store.engine.begin() as connection:
        connection.execute(access_grants.delete().where(access_grants.c.subject == "grp-cloud-ops"))
    done = runtime.service.review(token, response.thread_id, {"action": "submit"})
    assert (done.status, done.outcome) == ("denied", "denied")
    assert runtime.tickets.all() == []


def test_another_user_cannot_review_someone_elses_drafts(waiting):
    runtime, _, response = waiting
    with pytest.raises(NothingToResume):
        runtime.service.review(
            runtime.token_for(DEPARTMENT_MANAGER), response.thread_id, {"action": "submit"}
        )


def test_blocked_candidates_get_no_draft(runtime):
    question = f"How can we save money on {CRITICAL_RESOURCE.project_id}?"
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), question)
    assert (response.status, response.proposals, response.pending_action) == (
        "completed",
        [],
        None,
    )


def test_no_agent_role_can_raise_a_ticket_and_no_tool_writes_to_the_cloud(runtime):
    for role in ("intake", "cost_analysis", "optimization", "policy"):
        assert "create_ticket" not in [spec["name"] for spec in runtime.gateway.tool_specs(role)]
    every_tool = {
        spec["name"]
        for role in ("intake", "cost_analysis", "optimization", "policy", "ticketing")
        for spec in runtime.gateway.tool_specs(role)
    }
    # The only write is the ticket; nothing resizes, deletes, buys or tags a cloud resource.
    assert every_tool == {
        "resolve_project",
        "data_availability",
        "query_cost",
        "compare_periods",
        "explain_allocation",
        "search_documents",
        "optimization_candidates",
        "project_context",
        "commitment_coverage",
        "create_ticket",
        "get_ticket_status",  # read-only: whether a timed-out create_ticket went through
    }
