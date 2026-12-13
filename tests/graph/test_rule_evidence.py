"""The business rules must not depend on which tools the model chose to call.

Found on Bedrock (Sonnet 4.6, 2026-11-28): the optimization specialist finished
after ``optimization_candidates`` without ``project_context`` or
``commitment_coverage``. The rules then saw no end date and no coverage, passed a
12-month Savings Plan for a project ending in 3 months as "can be proposed", with
the vendor's gross saving as the net saving, and a ticket was raised on submit.
"""

import pytest

from finops_agent.graph.state import Limits
from finops_agent.identity.seed import CLOUD_ENGINEER
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import ENDING_PROJECT

QUESTION = f"How can we save money on {ENDING_PROJECT.project_id}?"


def skip_context(runtime) -> None:
    # One fault per optimization_tool call: the first call still asks for the
    # candidates, the second finishes instead of asking for context and coverage.
    runtime.sonnet.queue_fault("optimization_tool", "skip_context")
    runtime.sonnet.queue_fault("optimization_tool", "skip_context")


def by_id(response):
    return {item["recommendation_id"]: item for item in response.proposals}


def test_code_fetches_the_evidence_the_rules_need(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        skip_context(runtime)
        token = runtime.token_for(CLOUD_ENGINEER)
        response = runtime.service.ask(token, QUESTION)

        fetched = [
            (call["tool"], call.get("requested_by"))
            for call in response.tool_calls
            if call["tool"] in ("project_context", "commitment_coverage")
        ]
        assert sorted(fetched) == [("commitment_coverage", "rules"), ("project_context", "rules")]
        # Same outcome as when the model asks for them itself.
        assert set(by_id(response)) == {"REC-0103-IDLE"}
        assert ENDING_PROJECT.recommendation_id not in by_id(response)
        assert "before the 12-month term would end" in response.answer

        done = runtime.service.review(token, response.thread_id, {"action": "submit"})
        assert done.status == "completed"
        assert [ticket.key for ticket in runtime.tickets.all()] == ["OPS-1"]
        assert "REC-0103-IDLE" in runtime.tickets.all()[0].description


def test_without_the_evidence_a_commitment_is_blocked_not_proposed(gold_path):
    # No budget left for the extra calls: the rules must fail closed.
    limits = Limits(global_tool_calls=2)
    with build_local_runtime(gold_path, as_of="2026-06-22", limits=limits) as runtime:
        skip_context(runtime)
        response = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), QUESTION)
        assert [call["tool"] for call in response.tool_calls] == [
            "resolve_project",
            "optimization_candidates",
        ]  # no room for the extra lookups
        assert ENDING_PROJECT.recommendation_id not in by_id(response)
        line = next(line for line in response.answer.splitlines() if "REC-0103-SP (" in line)
        assert "blocked until its conditions are met" in line
        assert "could not be checked in this request" in line
        assert runtime.tickets.all() == []


@pytest.mark.parametrize("missing", ["project", "coverage"])
def test_rules_block_commitments_when_evidence_is_missing(missing):
    from datetime import date

    from finops_agent.checks.business_rules import assess_recommendations

    row = {
        "recommendation_id": "REC-SP",
        "recommendation_type": "commitment",
        "resource_id": "i-1",
        "account_id": "111111111111",
        "service": "Amazon EC2",
        "environment": "dev",
        "criticality": "normal",
        "recommended_action": "buy a savings plan",
        "currency": "USD",
        "commitment_term_months": 12,
        "generated_date": "2026-06-01",
    }
    saving = {
        "fact_id": "fact-x-01",
        "name": "vendor estimated monthly savings",
        "value": "2900.00",
        "unit": "USD",
        "dimensions": {"recommendation_id": "REC-SP"},
    }
    [item], derived = assess_recommendations(
        [row],
        [saving],
        project={"end_date": None} if missing == "coverage" else None,
        project_checked=missing != "project",
        budgets=[],
        coverage=[],
        coverage_facts=[],
        coverage_checked=missing != "coverage",
        as_of=date(2026, 6, 22),
    )
    assert item.verdict == "blocked"
    assert item.net_saving is None and derived == []
