import pytest

from finops_agent.query_service.cost_basis import resolve_cost_basis


@pytest.mark.parametrize(
    ("explicit", "question", "role", "user_default", "basis", "source"),
    [
        ("list_cost", "How much was the bill?", "finance_analyst", None, "list_cost", "explicit"),
        (None, "How much was the July bill?", "cloud_engineer", None, "billed_cost", "wording"),
        (None, "What did we spend in July?", "finance_analyst", None, "effective_cost", "wording"),
        (None, "What did the bill cost?", "cloud_engineer", None, "billed_cost", "wording"),
        (None, "Show PRJ-0102 for July", "manager", "billed_cost", "billed_cost", "user_default"),
        (None, "Show PRJ-0102 for July", "finance_analyst", None, "billed_cost", "role_default"),
        (None, "Show PRJ-0102 for July", "cloud_engineer", None, "effective_cost", "role_default"),
    ],
)
def test_cost_basis_precedence(explicit, question, role, user_default, basis, source):
    decision = resolve_cost_basis(
        explicit=explicit, question=question, role=role, user_default=user_default
    )
    assert (decision.cost_basis, decision.source) == (basis, source)
    assert decision.label
