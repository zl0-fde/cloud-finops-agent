"""The query service against the synthetic Gold data.

Expected numbers come from the scenario constants or from SQL written by hand
in this file, never from the builder under test.
"""

from datetime import date
from decimal import Decimal

import duckdb
import pytest

from finops_agent.contracts import CompareSpec, DataScope, Principal, QuerySpec
from finops_agent.query_service.executor import DuckDBExecutor
from finops_agent.query_service.service import QueryService
from finops_agent.synthetic.scenarios import (
    AMBIGUOUS_NAME,
    COST_BASIS,
    CREDIT,
    UNCLOSED_MONTH,
)


def facts(result, name):
    return {fact.unit: fact.value for fact in result.facts if fact.name == name}


def scoped(*departments: str, projects: tuple[str, ...] = ()) -> Principal:
    return Principal(
        user_id="u-scoped",
        role="finance_analyst",
        scope=DataScope(department_codes=departments, project_ids=projects),
    )


# --------------------------------------------------------------- failure stories


def test_credit_is_reported_as_a_one_off_not_a_usage_drop(query_service, admin, after_may_close):
    spec = CompareSpec(
        metric="effective_cost",
        period_prev=CREDIT.period_prev,
        period_curr=CREDIT.period_curr,
        filters={"project_id": (CREDIT.project_id,)},
    )
    result = query_service.compare_periods(admin, spec, after_may_close)

    assert result.status == "ok"
    (split,) = result.decomposition
    assert split.total_prev == CREDIT.usage_cost
    assert split.total_curr == CREDIT.net_curr
    assert split.total_change == CREDIT.credit
    assert split.usage_change == 0
    assert split.rate_change == 0
    assert split.credit_adjustment_change == CREDIT.credit
    assert split.one_off_dominant is True
    (item,) = result.one_off_items
    assert item["charge_category"] == "credit"
    assert item["original_billing_period"] == CREDIT.credit_original_period
    assert item["booked_in"] == CREDIT.period_curr
    assert any("one-off" in note for note in result.notes)
    assert facts(result, "credit_adjustment_change") == {CREDIT.currency: CREDIT.credit}


def test_two_cost_bases_are_returned_together_when_they_diverge(query_service, admin):
    spec = QuerySpec(
        metric="billed_cost",
        period_start=COST_BASIS.period,
        period_end=COST_BASIS.period,
        filters={"project_id": (COST_BASIS.project_id,)},
    )
    result = query_service.query_cost(admin, spec, date.fromisoformat(COST_BASIS.as_of))

    assert result.status == "ok"
    assert result.cost_basis == "billed_cost"
    assert facts(result, "total billed_cost") == {"SGD": COST_BASIS.billed_total}
    assert facts(result, "total effective_cost") == {"SGD": COST_BASIS.effective_total}
    (comparison,) = result.basis_comparison
    assert comparison.difference == COST_BASIS.billed_total - COST_BASIS.effective_total
    drivers = {row["charge_category"]: Decimal(row["difference"]) for row in comparison.drivers}
    assert drivers == {
        "purchase": COST_BASIS.upfront_purchase,
        "usage": -COST_BASIS.monthly_amortization,
    }


def test_close_bases_do_not_trigger_a_comparison(query_service, admin, after_may_close):
    spec = QuerySpec(
        metric="effective_cost",
        period_start=CREDIT.period_prev,
        period_end=CREDIT.period_prev,
        filters={"project_id": (CREDIT.project_id,)},
    )
    result = query_service.query_cost(admin, spec, after_may_close)
    assert result.status == "ok"
    assert result.basis_comparison == []
    assert [fact.name for fact in result.facts] == ["total effective_cost"]


def test_unclosed_month_is_reported_and_never_replaced(query_service, admin):
    as_of = date.fromisoformat(UNCLOSED_MONTH.as_of)
    period = UNCLOSED_MONTH.requested_period
    spec = QuerySpec(metric="effective_cost", period_start=period, period_end=period)
    result = query_service.query_cost(admin, spec, as_of)

    assert result.status == "period_not_closed"
    assert result.facts == []
    assert {row["provider"] for row in result.rows} == {"AWS", "AZURE"}
    assert {row["close_date"] for row in result.rows} == {UNCLOSED_MONTH.cloud_close_date}
    assert {row["latest_closed_period"] for row in result.rows} == {
        UNCLOSED_MONTH.latest_closed_cloud
    }
    assert result.provenance.data_through["ONPREM"] == UNCLOSED_MONTH.latest_closed_onprem

    # The same month is closed for on-prem, and the closed cloud month still works.
    onprem = spec.model_copy(update={"filters": {"provider": ("ONPREM",)}})
    assert query_service.query_cost(admin, onprem, as_of).status == "ok"
    earlier = QuerySpec(
        metric="effective_cost",
        period_start=UNCLOSED_MONTH.latest_closed_cloud,
        period_end=UNCLOSED_MONTH.latest_closed_cloud,
    )
    assert query_service.query_cost(admin, earlier, as_of).status == "ok"


def test_compare_needs_both_months_closed(query_service, admin):
    spec = CompareSpec(
        metric="effective_cost",
        period_prev=CREDIT.period_prev,
        period_curr=CREDIT.period_curr,
        filters={"project_id": (CREDIT.project_id,)},
    )
    result = query_service.compare_periods(admin, spec, date(2026, 6, 19))
    assert result.status == "period_not_closed"
    assert result.decomposition == []


def test_data_availability_lists_latest_closed_month_per_source(query_service, admin):
    result = query_service.data_availability(admin, date.fromisoformat(UNCLOSED_MONTH.as_of))
    assert {row["provider"]: row["latest_closed_period"] for row in result.rows} == {
        "AWS": UNCLOSED_MONTH.latest_closed_cloud,
        "AZURE": UNCLOSED_MONTH.latest_closed_cloud,
        "ONPREM": UNCLOSED_MONTH.latest_closed_onprem,
    }


# ------------------------------------------------------------ totals and scope


def test_total_covers_every_row_even_when_the_list_is_cut(
    query_service, admin, after_may_close, gold_path
):
    spec = QuerySpec(
        metric="effective_cost",
        period_start="2026-01",
        period_end="2026-03",
        group_by=("project_id",),
        top_n=3,
    )
    result = query_service.query_cost(admin, spec, after_may_close)

    connection = duckdb.connect(str(gold_path), read_only=True)
    expected = dict(
        connection.execute(
            # The serving view is in SGD (reporting currency); USD bills are converted
            # in Gold, so the total is one figure instead of one per currency.
            "SELECT currency, SUM(effective_cost) FROM gold.vw_finops_cost "
            "WHERE billing_period IN ('2026-01', '2026-02', '2026-03') GROUP BY currency"
        ).fetchall()
    )
    connection.close()

    assert result.truncated is True
    assert len(result.rows) == 3
    assert facts(result, "total effective_cost") == expected
    listed = sum(Decimal(row["value"]) for row in result.rows)
    assert listed < sum(expected.values())
    assert list(expected) == ["SGD"]
    assert not any("not added together" in note for note in result.notes)


def test_scope_limits_rows_to_the_callers_department(query_service, after_may_close, gold_path):
    spec = QuerySpec(metric="billed_cost", period_start="2026-02", period_end="2026-02")
    result = query_service.query_cost(scoped(CREDIT.department_code), spec, after_may_close)

    connection = duckdb.connect(str(gold_path), read_only=True)
    expected = dict(
        connection.execute(
            "SELECT currency, SUM(billed_cost) FROM gold.vw_finops_cost "
            "WHERE billing_period = '2026-02' AND department_code = ? GROUP BY currency",
            [CREDIT.department_code],
        ).fetchall()
    )
    connection.close()

    assert result.status == "ok"
    assert facts(result, "total billed_cost") == expected
    assert CREDIT.department_code in result.provenance.scope_applied


def test_selection_outside_scope_is_denied_without_numbers(query_service, after_may_close):
    spec = QuerySpec(
        metric="billed_cost",
        period_start=COST_BASIS.period,
        period_end=COST_BASIS.period,
        filters={"project_id": (COST_BASIS.project_id,)},
    )
    result = query_service.query_cost(scoped(CREDIT.department_code), spec, after_may_close)
    assert (result.status, result.error_code) == ("denied", "denied")
    assert result.facts == [] and result.rows == []

    granted = scoped(CREDIT.department_code, projects=(COST_BASIS.project_id,))
    assert query_service.query_cost(granted, spec, after_may_close).status == "ok"


def test_caller_without_any_scope_is_denied(query_service, after_may_close):
    nobody = Principal(user_id="u-none", role="manager", scope=DataScope())
    spec = QuerySpec(metric="billed_cost", period_start="2026-02", period_end="2026-02")
    assert query_service.query_cost(nobody, spec, after_may_close).status == "denied"
    assert query_service.resolve_project(nobody, "PRJ-0101", after_may_close).status == "denied"


def test_missing_data_is_not_reported_as_zero(query_service, admin, after_may_close):
    unknown = QuerySpec(
        metric="effective_cost",
        period_start="2026-02",
        period_end="2026-02",
        filters={"project_id": ("PRJ-9999",)},
    )
    result = query_service.query_cost(admin, unknown, after_may_close)
    assert result.status == "no_data"
    assert result.facts == []

    # The project has a credit in May only; April has no credit rows at all.
    no_credit_month = QuerySpec(
        metric="effective_cost",
        period_start=CREDIT.period_prev,
        period_end=CREDIT.period_prev,
        filters={"project_id": (CREDIT.project_id,), "charge_category": ("credit",)},
    )
    result = query_service.query_cost(admin, no_credit_month, after_may_close)
    assert result.status == "no_data"
    assert "not a cost of zero" in result.message


def test_invalid_requests_come_back_as_a_status_not_an_exception(
    query_service, admin, after_may_close
):
    spec = QuerySpec(
        metric="effective_cost",
        period_start="2026-02",
        period_end="2026-02",
        group_by=("owner_name",),
    )
    result = query_service.query_cost(admin, spec, after_may_close)
    assert (result.status, result.error_code) == ("invalid_request", "invalid_request")
    assert result.provenance.query_ids == ()  # rejected before any query ran


def test_usage_quantity_is_grouped_by_service_and_has_no_cost_basis(
    query_service, admin, after_may_close
):
    spec = QuerySpec(
        metric="usage_quantity",
        period_start=CREDIT.period_prev,
        period_end=CREDIT.period_prev,
        group_by=("service",),
        filters={"project_id": (CREDIT.project_id,)},
    )
    result = query_service.query_cost(admin, spec, after_may_close)
    assert result.status == "ok"
    assert result.cost_basis is None
    assert [fact.unit for fact in result.facts] == ["units"]
    assert result.facts[0].value == Decimal("172000.00")


# -------------------------------------------------------------- project names


def test_unique_exact_match_resolves(query_service, admin, after_may_close):
    for text in (CREDIT.project_id, CREDIT.project_name.upper(), "  prj-0101 "):
        result = query_service.resolve_project(admin, text, after_may_close)
        assert result.status == "ok"
        assert [row["project_id"] for row in result.candidates] == [CREDIT.project_id]


def test_shared_name_and_partial_match_ask_the_user(query_service, admin, after_may_close):
    same_name = query_service.resolve_project(admin, AMBIGUOUS_NAME.name, after_may_close)
    assert same_name.status == "needs_clarification"
    assert tuple(row["project_id"] for row in same_name.candidates) == AMBIGUOUS_NAME.project_ids

    keyword = query_service.resolve_project(admin, AMBIGUOUS_NAME.keyword, after_may_close)
    assert keyword.status == "needs_clarification"
    assert (
        tuple(row["project_id"] for row in keyword.candidates) == AMBIGUOUS_NAME.keyword_project_ids
    )

    broad = query_service.resolve_project(admin, "prj", after_may_close)
    assert broad.status == "needs_clarification"
    assert len(broad.candidates) == 5


def test_project_lookup_only_sees_projects_in_scope(query_service, after_may_close):
    result = query_service.resolve_project(
        scoped(COST_BASIS.department_code), AMBIGUOUS_NAME.name, after_may_close
    )
    # The other project with the same name belongs to another institution.
    assert result.status == "ok"
    assert [row["project_id"] for row in result.candidates] == [COST_BASIS.project_id]
    hidden = query_service.resolve_project(
        scoped(COST_BASIS.department_code), CREDIT.project_id, after_may_close
    )
    assert hidden.status == "no_data"


# ------------------------------------------------- month-over-month, by hand


@pytest.fixture
def tiny_service(tmp_path):
    """Four hand-made rows per month so the split can be checked on paper."""
    path = tmp_path / "tiny.duckdb"
    connection = duckdb.connect(str(path))
    connection.execute("CREATE SCHEMA gold")
    connection.execute(
        "CREATE TABLE gold.agg_daily_cost (billing_period VARCHAR, provider VARCHAR, "
        "account_id VARCHAR, project_id VARCHAR, department_code VARCHAR, service VARCHAR, "
        "charge_category VARCHAR, currency VARCHAR, usage_quantity DECIMAL(18,2), "
        "billed_cost DECIMAL(18,2), effective_cost DECIMAL(18,2), list_cost DECIMAL(18,2))"
    )
    rows = [
        # Compute: 100 units at 10.00, then 120 units at 11.00.
        ("2026-01", "Compute", "usage", 100, 1000),
        ("2026-02", "Compute", "usage", 120, 1320),
        # Storage is new in February.
        ("2026-02", "Storage", "usage", 50, 500),
        ("2026-02", "Compute", "tax", 0, 70),
        ("2026-02", "Compute", "adjustment", 0, -50),
    ]
    for period, service, category, quantity, cost in rows:
        connection.execute(
            "INSERT INTO gold.agg_daily_cost VALUES "
            "(?, 'AWS', 'A1', 'P1', 'D1', ?, ?, 'SGD', ?, ?, ?, ?)",
            [period, service, category, quantity, cost, cost, cost],
        )
    connection.execute(
        "CREATE TABLE gold.gold_publications AS SELECT 'AWS' AS provider, "
        "'2026-02' AS billing_period, DATE '2026-03-24' AS published_date"
    )
    connection.close()
    executor = DuckDBExecutor(path)
    yield QueryService(executor)
    executor.close()


def test_change_is_split_into_usage_rate_and_one_off_parts(tiny_service, admin):
    spec = CompareSpec(
        metric="effective_cost",
        period_prev="2026-01",
        period_curr="2026-02",
        breakdown_by="service",
    )
    result = tiny_service.compare_periods(admin, spec, date(2026, 4, 1))

    (split,) = result.decomposition
    assert (split.total_prev, split.total_curr, split.total_change) == (1000, 1840, 840)
    # Usage: 20 more Compute units at the old rate of 10.00, plus all of new Storage.
    assert split.usage_change == Decimal("700.00")
    # Rate: 120 units cost 1.00 more each.
    assert split.rate_change == Decimal("120.00")
    assert split.credit_adjustment_change == Decimal("-50.00")
    assert split.other_change == Decimal("70.00")
    parts = (
        split.usage_change + split.rate_change + split.credit_adjustment_change + split.other_change
    )
    assert parts == split.total_change
    assert split.credit_adjustment_share == Decimal("0.0595")
    assert split.one_off_dominant is False
    assert result.one_off_items == []
    assert [(row["service"], row["change"]) for row in result.rows] == [
        ("Storage", "500.00"),
        ("Compute", "340.00"),
    ]


def test_split_adds_up_for_every_department(query_service, admin, after_may_close, gold_path):
    connection = duckdb.connect(str(gold_path), read_only=True)
    departments = [
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT department_code FROM gold.agg_daily_cost ORDER BY 1"
        ).fetchall()
    ]
    connection.close()
    checked = 0
    for department in departments:
        spec = CompareSpec(
            metric="billed_cost",
            period_prev="2026-03",
            period_curr="2026-04",
            filters={"department_code": (department,)},
        )
        result = query_service.compare_periods(admin, spec, after_may_close)
        for split in result.decomposition:
            parts = (
                split.usage_change
                + split.rate_change
                + split.credit_adjustment_change
                + split.other_change
            )
            assert parts == split.total_change == split.total_curr - split.total_prev
            checked += 1
    assert checked >= len(departments) - 1
