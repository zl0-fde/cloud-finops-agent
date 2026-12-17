"""Measures the saving of each carried-out proposal (docs/PROJECT_SPEC.md section 10, step 8).

For every submitted proposal, once its ticket is resolved as done:

1. The **baseline** is the last full month before the change.
2. The **measured month** is the first full month that starts after the change
   and ends at least 30 days after it, so the change has had 30 days to show.
3. Both months must be closed; until then the proposal waits for data.
4. The resource's amortized cost (``effective_cost``) in both months comes from
   the query service, never from a model. A month with no cost rows for the
   resource (it was deleted) counts as zero.
5. Months differ in length, so both are turned into a cost per day and the
   difference is expressed per average month (30.4375 days):
   ``actual = (baseline/days_b - measured/days_m) * 30.4375``.
6. The realisation is ``actual / estimated``. Amounts in different currencies are
   never compared: the proposal is reported without a ratio.

The result keeps the fact ids and query ids it was computed from, so a number can
be traced back like any answer's.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from finops_agent.contracts import DataScope, Principal
from finops_agent.contracts.query import QuerySpec

AVERAGE_MONTH_DAYS = Decimal("30.4375")
OBSERVATION_DAYS = 30
CENT = Decimal("0.01")
# The back-office job reads cost data with the whole scope; it never answers a user.
JOB_PRINCIPAL = Principal(user_id="savings-realisation-job", role="admin",
                          scope=DataScope(all_data=True))  # fmt: skip


class TicketSource(Protocol):
    def resolution(self, proposal_id: str) -> tuple[str, str | None] | None: ...


def month_of(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def month_start(period: str) -> date:
    year, month = map(int, period.split("-"))
    return date(year, month, 1)


def days_in(period: str) -> int:
    start = month_start(period)
    return calendar.monthrange(start.year, start.month)[1]


def next_month(period: str) -> str:
    start = month_start(period)
    return month_of(start + timedelta(days=days_in(period)))


def previous_month(period: str) -> str:
    return month_of(month_start(period) - timedelta(days=1))


def months_for(changed_on: date) -> tuple[str, str]:
    """The baseline month and the measured month of a change carried out on ``changed_on``."""
    baseline = previous_month(month_of(changed_on))
    measured = next_month(month_of(changed_on))
    while month_start(measured) + timedelta(days=days_in(measured) - 1) < changed_on + timedelta(
        days=OBSERVATION_DAYS
    ):
        measured = next_month(measured)
    return baseline, measured


@dataclass
class MonthCost:
    status: str  # ok | no_rows | not_closed | error
    amount: Decimal = Decimal("0")
    currency: str | None = None
    fact_ids: list[str] = field(default_factory=list)
    query_ids: list[str] = field(default_factory=list)


def resource_month_cost(
    query_service: Any, project_id: str, resource_id: str, period: str, as_of: date
) -> MonthCost:
    result = query_service.query_cost(
        JOB_PRINCIPAL,
        QuerySpec(
            metric="effective_cost",
            period_start=period,
            period_end=period,
            filters={"project_id": (project_id,), "resource_id": (resource_id,)},
        ),
        as_of,
    )
    query_ids = list(result.provenance.query_ids) if result.provenance else []
    if result.status == "period_not_closed":
        return MonthCost("not_closed", query_ids=query_ids)
    if result.status == "no_data" or (result.status == "ok" and not result.facts):
        return MonthCost("no_rows", query_ids=query_ids)
    if result.status != "ok":
        return MonthCost("error", query_ids=query_ids)
    currencies = {fact.unit for fact in result.facts}
    if len(currencies) != 1:
        return MonthCost("error", query_ids=query_ids)  # never add currencies
    return MonthCost(
        "ok",
        amount=sum((Decimal(str(fact.value)) for fact in result.facts), Decimal("0")),
        currency=currencies.pop(),
        fact_ids=[fact.fact_id for fact in result.facts],
        query_ids=query_ids,
    )


def measure(
    proposal: dict[str, Any], tickets: TicketSource, query_service: Any, today: date
) -> dict[str, Any]:
    """The realisation record of one submitted proposal, as of ``today``."""
    draft = proposal["draft"]
    record: dict[str, Any] = {
        "proposal_id": proposal["proposal_id"],
        "project_id": draft["project_id"],
        "resource_id": draft["resource_id"],
        "ticket_key": proposal.get("ticket_key"),
        "currency": draft.get("currency"),
        "estimated_monthly": draft.get("estimated_net_monthly_saving"),
        "fact_ids": [],
        "query_ids": [],
    }
    resolution = tickets.resolution(proposal["proposal_id"])
    if resolution is None or resolution[0] not in ("Done", "Won't Do"):
        return {**record, "status": "waiting_for_change"}
    status, resolved_on = resolution
    if status == "Won't Do":
        return {**record, "status": "dropped", "note": "The change was not carried out."}
    if not resolved_on:
        return {**record, "status": "waiting_for_change", "note": "Done, but no date given."}
    changed_on = date.fromisoformat(resolved_on)
    baseline_period, measured_period = months_for(changed_on)
    record.update(
        changed_on=resolved_on, baseline_period=baseline_period, measured_period=measured_period
    )
    before = resource_month_cost(
        query_service, draft["project_id"], draft["resource_id"], baseline_period, today
    )
    after = resource_month_cost(
        query_service, draft["project_id"], draft["resource_id"], measured_period, today
    )
    record["query_ids"] = before.query_ids + after.query_ids
    record["fact_ids"] = before.fact_ids + after.fact_ids
    if "not_closed" in (before.status, after.status):
        note = f"{measured_period} is not closed yet."
        return {**record, "status": "waiting_for_data", "note": note}
    if before.status != "ok":
        note = f"No cost for the resource in {baseline_period} to compare with."
        return {**record, "status": "no_data", "note": note}
    if after.status == "error":
        return {**record, "status": "no_data", "note": "The measured month could not be read."}
    currency = before.currency
    if after.status == "ok" and after.currency != currency:
        return {
            **record,
            "status": "no_data",
            "note": "The two months are in different currencies.",
        }
    measured_cost = after.amount if after.status == "ok" else Decimal("0")
    per_day_before = before.amount / days_in(baseline_period)
    per_day_after = measured_cost / days_in(measured_period)
    actual = ((per_day_before - per_day_after) * AVERAGE_MONTH_DAYS).quantize(CENT, ROUND_HALF_UP)
    record.update(
        status="measured",
        currency=currency,
        baseline_cost=str(before.amount.quantize(CENT)),
        measured_cost=str(measured_cost.quantize(CENT)),
        actual_monthly=str(actual),
    )
    estimated = Decimal(str(draft.get("estimated_net_monthly_saving") or "0"))
    if draft.get("currency") != currency:
        record["note"] = (
            f"Estimated in {draft.get('currency')}, measured in {currency}: no ratio is given."
        )
    elif estimated > 0:
        record["realisation_pct"] = str((actual / estimated * 100).quantize(Decimal("0.1")))
    if after.status == "no_rows":
        record["note"] = f"No cost for the resource in {measured_period}: counted as zero."
    return record


@dataclass
class RealisationReport:
    counts: dict[str, int] = field(default_factory=dict)


def run(store: Any, tickets: TicketSource, query_service: Any, today: date) -> RealisationReport:
    """Re-measure every submitted proposal that is not measured yet."""
    report = RealisationReport()
    done = {item["proposal_id"] for item in store.realisations("measured")}
    done |= {item["proposal_id"] for item in store.realisations("dropped")}
    for proposal in store.submitted_proposals():
        if proposal["proposal_id"] in done:
            continue
        record = measure(proposal, tickets, query_service, today)
        store.save_realisation(record)
        report.counts[record["status"]] = report.counts.get(record["status"], 0) + 1
    return report
