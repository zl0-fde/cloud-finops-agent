"""Shared-cost allocation (POL-FIN-007) against the synthetic Gold data.

The expected figures are computed here with hand-written SQL, not by the service.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import duckdb

from finops_agent.contracts import DataScope, Principal

PROJECT, PERIOD = "PRJ-0102", "2026-05"
POOL = "(project_id LIKE 'PRJ-SHARED-%' OR project_id = 'UNKNOWN' OR project_id IS NULL)"


def by_name(result) -> dict[str, Decimal]:
    return {fact.name: fact.value for fact in result.facts}


def expected(gold_path):
    with duckdb.connect(str(gold_path), read_only=True) as con:
        direct, pool, all_direct = con.execute(
            f"""
            SELECT
              sum(effective_cost) FILTER (WHERE project_id = ?),
              sum(effective_cost) FILTER (WHERE {POOL}),
              sum(effective_cost) FILTER (WHERE NOT {POOL})
            FROM gold.agg_daily_cost WHERE billing_period = ?
            """,
            [PROJECT, PERIOD],
        ).fetchone()
    cent = Decimal("0.01")
    direct, pool, all_direct = (Decimal(str(v)).quantize(cent) for v in (direct, pool, all_direct))
    allocated = (pool * direct / all_direct).quantize(cent, ROUND_HALF_UP)
    return direct, pool, all_direct, allocated


def test_shared_pool_is_allocated_in_proportion_to_direct_cost(query_service, admin, gold_path):
    result = query_service.explain_allocation(admin, PROJECT, PERIOD, date(2026, 6, 22))
    assert result.status == "ok"
    facts = by_name(result)
    direct, pool, all_direct, allocated = expected(gold_path)

    assert facts["direct cost"] == direct
    assert facts["shared pool"] == pool
    assert facts["all projects' direct cost"] == all_direct
    assert facts["allocated shared cost"] == allocated
    assert facts["fully loaded cost"] == direct + allocated
    assert facts["allocation share"] == (direct / all_direct * 100).quantize(Decimal("0.01"))
    # The pool items add up to the pool, and the policy is named in the notes.
    items = [f.value for f in result.facts if f.name.startswith("shared pool item")]
    assert items and sum(items) == pool
    assert any("POL-FIN-007" in note for note in result.notes)


def test_allocation_outside_scope_is_denied_without_numbers(query_service):
    other = Principal(
        user_id="u-other", role="cloud_engineer", scope=DataScope(project_ids=("PRJ-0101",))
    )
    result = query_service.explain_allocation(other, PROJECT, PERIOD, date(2026, 6, 22))
    assert result.status == "denied"
    assert result.facts == []


def test_allocation_needs_a_closed_month(query_service, admin):
    result = query_service.explain_allocation(admin, PROJECT, "2026-06", date(2026, 6, 22))
    assert result.status == "period_not_closed"
    assert result.facts == []


def test_shared_projects_themselves_are_not_allocated(query_service, admin):
    result = query_service.explain_allocation(admin, "PRJ-SHARED-NET", PERIOD, date(2026, 6, 22))
    assert result.status != "ok"
    assert result.facts == []
