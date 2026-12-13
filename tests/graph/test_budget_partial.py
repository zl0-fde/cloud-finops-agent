"""P4: the tool call budget runs out. Show what was found, say what is missing, guess nothing.

Production scenario (source: project notes 5.3 / Q041): a convoluted question
uses up the per-request tool budget. The answer keeps the checked part, code
(not the model) names the step that did not finish, the outcome is "partial",
and no figure is estimated for the missing part.
"""

from finops_agent.graph.state import Limits
from finops_agent.identity.seed import CLOUD_ENGINEER, DEPARTMENT_MANAGER
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import CREDIT, CRITICAL_RESOURCE

COMBINED = (
    f"Why did {CRITICAL_RESOURCE.project_id} cost go up last month and how can we optimize it?"
)
CHANGE = f"Why was {CREDIT.project_name} cheaper in May than in April?"


def _ask(gold_path, user, question, budget):
    limits = Limits(global_tool_calls=budget)
    with build_local_runtime(gold_path, as_of="2026-06-22", limits=limits) as runtime:
        return runtime.service.ask(runtime.token_for(user), question)


def test_an_answer_cut_short_by_the_budget_is_partial_and_says_what_is_missing(gold_path):
    response = _ask(gold_path, CLOUD_ENGINEER, COMBINED, budget=4)
    assert (response.status, response.outcome) == ("completed", "partial")
    assert "global_budget_exhausted" in response.flags
    assert "Not completed" in response.answer and "the optimization review" in response.answer
    assert "nothing was estimated" in response.answer
    assert "Data through" in response.answer  # the part that was found is still sourced


def test_with_no_result_at_all_nothing_is_shown_and_the_missing_step_is_named(gold_path):
    response = _ask(gold_path, DEPARTMENT_MANAGER, CHANGE, budget=1)
    assert response.outcome == "failed"
    assert "the cost analysis (change) did not finish" in response.answer
    assert "1 tool call)" in response.answer
    for amount in ("SGD 86,000.00", "SGD 77,000.00", "SGD -9,000.00"):
        assert amount not in response.answer
    assert response.facts == []


def test_a_budget_that_is_enough_leaves_the_answer_complete(gold_path):
    response = _ask(gold_path, DEPARTMENT_MANAGER, CHANGE, budget=4)
    assert response.outcome == "answered"
    assert "Not completed" not in response.answer
