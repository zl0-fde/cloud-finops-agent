"""A question that asks why a cost changed AND how to save money takes the optimization path.

Found on Bedrock (Claude Sonnet 4.6, 2026-11-28): "Why did Emergency Triage System cost go
up last month and how can we optimize it?" was triaged as cost_change, so only the cost
specialist ran and the critical-database rightsizing (REC-0104-RS, which the rules block)
was never looked at. The triage prompt now says which intent wins, and code widens
cost_change to optimization when the question plainly asks to save money.
"""

import pytest

from finops_agent.graph.workflow import _ASKS_TO_SAVE
from finops_agent.identity.seed import CLOUD_ENGINEER, DEPARTMENT_MANAGER
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import CREDIT, CRITICAL_RESOURCE

MIXED = (
    f"Why did {CRITICAL_RESOURCE.project_name} cost go up last month and how can we optimize it?"
)
WIDENED = "intent_widened:cost_change->optimization"


def nodes(response) -> set[str]:
    return {call["node"] for call in response.model_calls}


def test_a_mixed_question_triaged_as_a_change_still_gets_the_optimization_path(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        runtime.haiku.queue_fault("triage", "single_intent")
        response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), MIXED)

    assert response.intent == "optimization"
    assert WIDENED in response.flags
    assert {"cost_analysis", "optimization", "supervisor"} <= nodes(response)
    tools = {call["tool"] for call in response.tool_calls}
    assert {"compare_periods", "optimization_candidates"} <= tools
    # The critical production database is checked and blocked, never drafted.
    assert CRITICAL_RESOURCE.recommendation_id in response.answer
    assert CRITICAL_RESOURCE.recommendation_id not in {
        draft["recommendation_id"] for draft in response.proposals
    }


def test_a_mixed_question_triaged_correctly_is_not_flagged(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), MIXED)
    assert response.intent == "optimization"
    assert WIDENED not in response.flags


def test_a_plain_change_question_stays_a_change(gold_path):
    question = f"Why was {CREDIT.project_name} cheaper in May than in April?"
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        response = runtime.service.ask(runtime.token_for(DEPARTMENT_MANAGER), question)
    assert response.intent == "cost_change"
    assert WIDENED not in response.flags


@pytest.mark.parametrize(
    "question",
    [
        "How can we optimize PRJ-0104?",
        "Why did it go up, and how could we cut cost?",
        "Is there a saving if we rightsize the database?",
        "How can we reduce the bill for PRJ-0101?",
        "Why did it rise and what savings are there?",
    ],
)
def test_asks_to_save(question):
    assert _ASKS_TO_SAVE.search(question)


@pytest.mark.parametrize(
    "question",
    [
        "Why did the cost reduce in May?",
        "Who must approve a Savings Plan purchase?",
        "Why was it cheaper than last month?",
        "How does our savings plan coverage affect the change?",
    ],
)
def test_does_not_ask_to_save(question):
    assert not _ASKS_TO_SAVE.search(question)
