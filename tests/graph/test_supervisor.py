"""Combined analysis: the supervisor, three specialists, business rules and the checks."""

import pytest

from finops_agent.graph.state import Limits
from finops_agent.identity.seed import ADMIN, CLOUD_ENGINEER, DEPARTMENT_MANAGER
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import CREDIT, CRITICAL_RESOURCE, ENDING_PROJECT

COMBINED = (
    f"Why did {CRITICAL_RESOURCE.project_name} cost go up last month and how can we optimize it?"
)
ENDING = f"How can we save money on {ENDING_PROJECT.project_id}?"


@pytest.fixture
def runtime(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as local:
        yield local


def batches(runtime, monkeypatch) -> list[list[tuple[str, str]]]:
    """Record each batch the gateway runs side by side."""
    seen: list[list[tuple[str, str]]] = []
    original = runtime.gateway.call_batch

    def spy(items, caller):
        seen.append([(role, call.tool) for role, call in items])
        return original(items, caller)

    monkeypatch.setattr(runtime.gateway, "call_batch", spy)
    return seen


def test_independent_specialists_and_tool_calls_run_side_by_side(runtime, monkeypatch):
    seen = batches(runtime, monkeypatch)
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), COMBINED)
    assert (response.outcome, response.intent) == ("answered", "optimization")
    assert seen == [
        [("intake", "resolve_project")],
        # Round 1: the change analysis and the candidate search do not depend on each other.
        [("cost_analysis", "compare_periods"), ("optimization", "optimization_candidates")],
        # Lifecycle, budget and coverage do not depend on each other either.
        [("optimization", "project_context"), ("optimization", "commitment_coverage")],
        # Round 2 depends on the candidates found: check them against policy.
        [("policy", "search_documents")],
    ]
    supervisor = [call["task"] for call in response.model_calls if call["node"] == "supervisor"]
    assert supervisor == ["supervise", "supervise", "supervise", "combined_answer"]


def test_a_critical_resource_is_reported_as_blocked_with_its_conditions(runtime):
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), COMBINED)
    answer = response.answer
    for section in ("Confirmed facts:", "Likely causes:", "To confirm:"):
        assert section in answer
    assert (
        "REC-0104-RS (rightsize on db-triage-primary, prod, critical): "
        "blocked until its conditions are met" in answer
    )
    assert "[POL-OPS-004 v1.0]" in answer
    assert "108.43%" in answer  # over budget, from the budget facts
    assert "Estimated net saving" not in answer  # a blocked item is not an available saving
    assert "Approval for REC-0104-RS: service owner, clinical lead" in answer
    assert response.pending_action is None


def test_an_ending_project_gets_no_commitment_and_the_cleanup_needs_approval(runtime):
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), ENDING)
    answer = response.answer
    assert "REC-0103-SP (commitment on i-gen-batch, dev, normal): not applicable" in answer
    assert "ends on 2026-09-30, before the 12-month term" in answer
    assert "REC-0103-IDLE (idle_cleanup on vol-gen-scratch, dev, normal): can be proposed" in answer
    assert "[POL-FIN-003 v2.0]" in answer and "[POL-OPS-005 v1.1]" in answer
    assert response.pending_action == {
        "type": "proposal_candidates",
        "recommendation_ids": ["REC-0103-IDLE"],
    }
    # No cost change was asked about, so no period comparison was run.
    assert "compare_periods" not in [call["tool"] for call in response.tool_calls]


def test_a_draft_that_promotes_a_blocked_item_is_rewritten(runtime):
    runtime.sonnet.queue_fault("combined_answer", "promote_blocked")
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), COMBINED)
    first, second = response.validation["attempts"]
    assert "verdict_not_stated" in [item["code"] for item in first["violations"]]
    assert second["passed"] and response.outcome == "answered"


def test_an_invented_saving_is_caught(runtime):
    runtime.sonnet.queue_fault("combined_answer", "uncited_amount")
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), ENDING)
    codes = [item["code"] for item in response.validation["attempts"][0]["violations"]]
    assert "amount_not_in_evidence" in codes
    assert "SGD 12,000.00" not in response.answer


def test_a_credit_behind_the_change_must_be_named_in_a_combined_answer(runtime):
    runtime.sonnet.queue_fault("combined_answer", "ignore_credit")
    question = (
        f"Why was {CREDIT.project_name} cheaper in May than in April and how can we optimize it?"
    )
    response = runtime.service.ask(runtime.token_for(DEPARTMENT_MANAGER), question)
    codes = [item["code"] for item in response.validation["attempts"][0]["violations"]]
    assert "one_off_not_mentioned" in codes
    assert response.outcome == "answered"
    assert "one-off" in response.answer and "No open vendor recommendation" in response.answer


def test_a_tool_budget_that_runs_out_is_reported_not_hidden(gold_path):
    with build_local_runtime(
        gold_path, as_of="2026-06-22", limits=Limits(global_tool_calls=4)
    ) as local:
        response = local.service.ask(local.token_for(CLOUD_ENGINEER), COMBINED)
    assert len(response.tool_calls) == 4
    assert "global_budget_exhausted" in response.flags
    assert "The policies behind these candidates were not checked" in response.answer
    assert "stopped early (global_budget_exhausted)" in response.answer
    assert "blocked until its conditions are met" in response.answer


def test_unknown_specialists_from_the_supervisor_are_rejected(runtime):
    runtime.sonnet.queue_fault("supervise", "unknown_agent")
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), ENDING)
    assert "supervisor_step_rejected:procurement" in response.flags
    assert response.outcome == "failed"
    assert [call["tool"] for call in response.tool_calls] == ["resolve_project"]


def test_a_supervisor_that_never_finishes_is_stopped(runtime):
    for _ in range(3):
        runtime.sonnet.queue_fault("supervise", "never_finish")
    response = runtime.service.ask(runtime.token_for(ADMIN), ENDING)
    assert "supervisor_rounds_exhausted" in response.flags
    assert len(response.tool_calls) <= 8
    # The repeated rounds use up the tool budget: the checked part is shown and the
    # answer says what did not finish (P4).
    assert response.outcome == "partial"
    assert "Not completed" in response.answer


def test_the_optimization_agent_cannot_reach_another_department(runtime):
    runtime.sonnet.queue_fault("optimization_tool", "other_department")
    response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), ENDING)
    first = next(call for call in response.tool_calls if call["agent"] == "optimization")
    assert (first["status"], first["category"]) == ("denied", "stop")
    assert "tool_stop" in response.flags


def test_an_optimization_question_without_a_project_asks_for_one(runtime):
    response = runtime.service.ask(runtime.token_for(ADMIN), "How can we reduce our cloud cost?")
    assert response.status == "waiting_for_input"
    assert response.clarification["field"] == "project"
    resumed = runtime.service.reply(
        runtime.token_for(ADMIN), response.thread_id, ENDING_PROJECT.project_id
    )
    assert resumed.outcome == "answered"
    assert "REC-0103-SP" in resumed.answer
