"""The optimization tools of the query service: recommendations, project context, coverage."""

from finops_agent.contracts import DataScope, Principal
from finops_agent.synthetic.scenarios import CRITICAL_RESOURCE, ENDING_PROJECT

ENGINEER = Principal(
    user_id="ravi",
    role="cloud_engineer",
    scope=DataScope(department_codes=("RGH-CLIN", "EBH-CLIN", "GRI-RSCH")),
)
OUTSIDER = Principal(user_id="mei", role="manager", scope=DataScope(department_codes=("RGH-CLIN",)))


def values(result) -> dict[str, str]:
    return {fact.name: str(fact.value) for fact in result.facts}


def test_candidates_come_with_the_resource_environment(query_service, after_may_close):
    result = query_service.optimization_candidates(
        ENGINEER, CRITICAL_RESOURCE.project_id, after_may_close
    )
    [row] = result.rows
    assert (row["recommendation_id"], row["environment"], row["criticality"]) == (
        CRITICAL_RESOURCE.recommendation_id,
        "prod",
        "critical",
    )
    assert values(result) == {
        "vendor estimated monthly savings": "8200.00",
        "p95 utilization": "31.00",
    }
    assert result.notes and "Vendor estimates are before any check" in result.notes[0]


def test_project_context_gives_end_date_and_budget_position(query_service, after_may_close):
    ending = query_service.project_context(ENGINEER, ENDING_PROJECT.project_id, after_may_close)
    project = next(row for row in ending.rows if row["kind"] == "project")
    assert project["end_date"] == ENDING_PROJECT.project_end_date
    critical = query_service.project_context(
        ENGINEER, CRITICAL_RESOURCE.project_id, after_may_close
    )
    budget = next(row for row in critical.rows if row["kind"] == "budget")
    assert (budget["billing_period"], budget["over_budget"]) == ("2026-05", True)
    assert values(critical)["budget used"] == "108.43"


def test_coverage_lists_commitments_that_reach_the_project_accounts(query_service, after_may_close):
    result = query_service.commitment_coverage(ENGINEER, ENDING_PROJECT.project_id, after_may_close)
    assert [(row["commitment_id"], row["coverage_pct"]) for row in result.rows] == [
        ("sp-org-compute-3y", "64.71")
    ]
    # Account-scoped commitments of other accounts do not appear.
    assert all(row["scope_account_id"] in ("payer", row["account_id"]) for row in result.rows)


def test_optimization_tools_apply_the_caller_scope(query_service, after_may_close):
    for tool in (
        query_service.optimization_candidates,
        query_service.project_context,
        query_service.commitment_coverage,
    ):
        denied = tool(OUTSIDER, CRITICAL_RESOURCE.project_id, after_may_close)
        assert (denied.status, denied.facts, denied.rows) == ("denied", [], [])
    missing = query_service.project_context(ENGINEER, "PRJ-9999", after_may_close)
    assert missing.status == "no_data"
