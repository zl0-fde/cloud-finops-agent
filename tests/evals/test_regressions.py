"""The defects reproduced in the repository audit (REP-01 to REP-07), as regression tests.

Each test names the reproduction it guards. Some reuse a security case from the
evaluation, so the release gate and the test suite check the same thing.
"""

from datetime import date
from decimal import Decimal

import duckdb
import pytest
from pydantic import ValidationError

from finops_agent.checks.evidence import validate_answer
from finops_agent.contracts import DataScope, Principal
from finops_agent.contracts.money import to_decimal
from finops_agent.contracts.query import CompareSpec, Fact, QuerySpec
from finops_agent.evals import security
from finops_agent.identity.seed import DEPARTMENT_MANAGER
from finops_agent.runtime.local import build_local_runtime

ADMIN = Principal(user_id="a", role="admin", scope=DataScope(all_data=True))


def fact(fact_id, value, unit, **dimensions):
    return {
        "fact_id": fact_id,
        "name": "total effective_cost",
        "value": value,
        "unit": unit,
        "dimensions": dimensions,
    }


def codes(text, facts):
    report = validate_answer(
        text, evidence={"facts": facts}, cost_basis="effective_cost", periods=()
    )
    return [item.code for item in report.violations]


def test_rep01_a_number_must_belong_to_the_fact_it_cites():
    rds = fact("fact-aaaa0001-01", "1234.00", "SGD", service="Amazon RDS")
    ec2 = fact("fact-aaaa0001-02", "5678.00", "SGD", service="Amazon EC2")
    # Wrong currency for an existing number.
    wrong_currency = "On the amortized basis Amazon EC2 cost USD 1,234.00 [fact-aaaa0001-01]."
    assert "amount_not_in_evidence" in codes(wrong_currency, [rds, ec2])
    assert "figure_not_matching_cited_fact" in codes(wrong_currency, [rds, ec2])
    # Right currency, number from another fact.
    swapped = "On the amortized basis Amazon EC2 cost SGD 1,234.00 [fact-aaaa0001-02]."
    assert codes(swapped, [rds, ec2]) == ["figure_not_matching_cited_fact"]
    honest = "On the amortized basis Amazon EC2 cost SGD 5,678.00 [fact-aaaa0001-02]."
    assert codes(honest, [rds, ec2]) == []


def test_rep02_totals_cover_every_row_whatever_top_n(query_service, gold_path):
    con = duckdb.connect(str(gold_path), read_only=True)
    expected = {
        period: Decimal(
            con.execute(
                "SELECT SUM(effective_cost) FROM gold.vw_finops_cost "
                "WHERE billing_period = ? AND currency = 'SGD'",
                [period],
            ).fetchone()[0]
        )
        for period in ("2026-04", "2026-05")
    }
    services = con.execute(
        "SELECT COUNT(DISTINCT service) FROM gold.vw_finops_cost WHERE billing_period = '2026-05'"
    ).fetchone()[0]
    con.close()
    assert services > 1
    as_of = date(2026, 6, 22)
    lookup = query_service.query_cost(
        ADMIN,
        QuerySpec(
            metric="effective_cost",
            period_start="2026-05",
            period_end="2026-05",
            group_by=("service",),
            top_n=1,
        ),
        as_of,
    )
    totals = {item.unit: item.value for item in lookup.facts if item.name == "total effective_cost"}
    assert totals["SGD"] == expected["2026-05"]
    change = query_service.compare_periods(
        ADMIN,
        CompareSpec(
            metric="effective_cost",
            period_prev="2026-04",
            period_curr="2026-05",
            breakdown_by="service",
            top_n=1,
        ),
        as_of,
    )
    deltas = {item.unit: item.value for item in change.facts if item.name == "total_change"}
    assert deltas["SGD"] == expected["2026-05"] - expected["2026-04"]


def test_rep03_a_historical_policy_is_checked_on_its_own_date(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        response = runtime.service.ask(
            runtime.token_for(DEPARTMENT_MANAGER),
            "Who had to approve a Savings Plan purchase in June 2025?",
        )
    assert response.validation["passed"] is True
    assert "[POL-FIN-003 v1.0]" in response.answer
    assert response.params["as_of_date"] == "2025-06-30"


@pytest.mark.parametrize(
    "case", [security.review_after_revocation, security.reply_after_revocation]
)
def test_rep04_resuming_checks_current_access(gold_path, tmp_path, case):
    passed, detail = case(gold_path, tmp_path)
    assert passed, detail


def test_rep05_the_cleaned_answer_is_the_one_returned(gold_path, tmp_path):
    passed, detail = security.secret_in_answer(gold_path, tmp_path)
    assert passed, detail


def test_rep06_non_finite_amounts_are_rejected():
    for value in ("NaN", "Infinity", "-Infinity", float("nan")):
        with pytest.raises(ValueError):
            to_decimal(value)
    with pytest.raises(ValidationError):
        Fact(fact_id="f", name="n", value=Decimal("NaN"), unit="SGD", query_id="q")
    with pytest.raises(ValidationError):
        QuerySpec(
            metric="effective_cost",
            period_start="2026-05",
            period_end="2026-05",
            top_n=float("nan"),
        )


def test_rep07_secrets_are_removed_before_any_checkpoint(gold_path, tmp_path):
    passed, detail = security.secret_in_question(gold_path, tmp_path)
    assert passed, detail
