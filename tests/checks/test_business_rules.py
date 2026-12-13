"""Business rules on vendor recommendations: can it be done, and what would it save?"""

from datetime import date
from decimal import Decimal

from finops_agent.checks.business_rules import assess_recommendations

AS_OF = date(2026, 6, 22)


def candidate(**overrides):
    row = {
        "recommendation_id": "REC-1",
        "recommendation_type": "rightsize",
        "resource_id": "r-1",
        "account_id": "111",
        "service": "Amazon EC2",
        "environment": "prod",
        "criticality": "normal",
        "recommended_action": "Downsize",
        "currency": "USD",
        "commitment_term_months": None,
        "generated_date": "2026-06-15",
    }
    row.update(overrides)
    return row


def facts_for(rec_id, saving="1000.00", utilization="20.00"):
    facts = [
        {
            "fact_id": f"fact-aa-{rec_id}-1",
            "name": "vendor estimated monthly savings",
            "value": saving,
            "unit": "USD",
            "dimensions": {"recommendation_id": rec_id},
        }
    ]
    if utilization is not None:
        facts.append(
            {
                "fact_id": f"fact-aa-{rec_id}-2",
                "name": "p95 utilization",
                "value": utilization,
                "unit": "percent",
                "dimensions": {"recommendation_id": rec_id},
            }
        )
    return facts


def coverage(commitment_type="savings_plan", pct="60.00", account="111", currency="USD"):
    row = {
        "commitment_id": "sp-1",
        "commitment_type": commitment_type,
        "account_id": account,
        "coverage_pct": pct,
        "currency": currency,
    }
    fact = {
        "fact_id": "fact-cc-01",
        "name": "commitment coverage",
        "value": pct,
        "unit": "percent",
        "dimensions": {"commitment_id": "sp-1", "account_id": account},
    }
    return [row], [fact]


def assess(rows, facts, *, project=None, budgets=(), cover=((), ())):
    # These rule tests assume the lookups happened; missing evidence is covered
    # in tests/graph/test_rule_evidence.py.
    return assess_recommendations(
        rows,
        facts,
        project=project,
        project_checked=True,
        budgets=list(budgets),
        coverage=list(cover[0]),
        coverage_facts=list(cover[1]),
        coverage_checked=True,
        as_of=AS_OF,
    )


def test_a_commitment_for_a_project_that_ends_inside_the_term_is_not_applicable():
    row = candidate(
        recommendation_id="REC-SP",
        recommendation_type="commitment",
        environment="dev",
        commitment_term_months=12,
    )
    [item], _ = assess([row], facts_for("REC-SP"), project={"end_date": "2026-09-30"})
    assert item.verdict == "not_applicable"
    assert "ends on 2026-09-30, before the 12-month term" in item.reasons[0]
    assert item.policy_document == "POL-FIN-003"
    # The same purchase for a project with no end date can go forward, with approval.
    [open_ended], _ = assess([row], facts_for("REC-SP"), project={"end_date": None})
    assert open_ended.verdict == "can_be_proposed" and open_ended.approval_required


def test_a_critical_production_resource_is_blocked_whatever_its_utilization():
    row = candidate(criticality="critical", service="Amazon RDS", currency="SGD")
    [item], _ = assess([row], facts_for("REC-1", utilization="5.00"))
    assert item.verdict == "blocked"
    assert item.change_class == "major change"
    assert item.approvers == [
        "service owner",
        "clinical lead of the service",
        "Change Advisory Board",
    ]
    assert any("Change Advisory Board approves" in step for step in item.preconditions)


def test_change_class_follows_environment_and_criticality():
    rows = [
        candidate(recommendation_id="A", criticality="high"),
        candidate(recommendation_id="B"),
        candidate(recommendation_id="C", environment="dev"),
    ]
    facts = facts_for("A") + facts_for("B") + facts_for("C")
    items = {item.recommendation_id: item for item in assess(rows, facts)[0]}
    assert (items["A"].change_class, items["A"].approvers) == (
        "normal change",
        ["service owner", "Change Advisory Board"],
    )
    assert items["B"].approvers == ["service owner"]
    assert items["C"].approvers == ["project owner"]


def test_rightsizing_needs_utilization_evidence():
    [item], _ = assess([candidate()], facts_for("REC-1", utilization=None))
    assert item.verdict == "not_applicable"
    assert item.reasons == ["the recommendation has no utilization evidence"]


def test_a_project_ending_within_three_months_is_not_rightsized():
    [item], _ = assess([candidate()], facts_for("REC-1"), project={"end_date": "2026-08-31"})
    assert item.verdict == "not_applicable"


def test_net_saving_deducts_coverage_only_for_services_the_commitment_covers():
    covered = assess([candidate()], facts_for("REC-1"), cover=coverage())[0][0]
    assert covered.net_saving == "400.00"  # 1,000.00 less 60% already covered
    assert covered.coverage_fact == "fact-cc-01"
    database = candidate(service="Amazon RDS")
    uncovered = assess([database], facts_for("REC-1"), cover=coverage())[0][0]
    assert uncovered.net_saving == "1000.00" and uncovered.coverage_fact is None
    other_currency = assess([candidate()], facts_for("REC-1"), cover=coverage(currency="SGD"))
    assert other_currency[0][0].net_saving == "1000.00"


def test_derived_savings_are_facts_an_answer_can_cite():
    items, derived = assess([candidate()], facts_for("REC-1"), cover=coverage())
    assert [(fact["name"], fact["value"], fact["unit"]) for fact in derived] == [
        ("estimated net monthly saving", "400.00", "USD")
    ]
    assert items[0].net_saving_fact == derived[0]["fact_id"]
    assert Decimal(derived[0]["value"]) == Decimal("400.00")


def test_over_budget_projects_are_flagged_and_proposable_items_come_first():
    rows = [
        candidate(recommendation_id="BLOCK", criticality="critical"),
        candidate(recommendation_id="SMALL"),
        candidate(recommendation_id="BIG"),
    ]
    facts = facts_for("BLOCK", "9000.00") + facts_for("SMALL", "100.00") + facts_for("BIG")
    items, _ = assess(rows, facts, budgets=[{"over_budget": True}])
    assert [item.recommendation_id for item in items] == ["BIG", "SMALL", "BLOCK"]
    assert items[0].priority == "high"
    assert "over its monthly budget" in items[0].reasons[-1]
    assert not any("budget" in reason for reason in items[-1].reasons)
