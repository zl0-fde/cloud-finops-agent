"""Finds cost anomalies in closed months and explains them.

    python -m finops_agent.anomalies       # daily, from cron

For the latest closed month, every project, and every service within each
project, is compared with its **baseline**: the median of the three closed
months before it (the median, so one earlier spike does not hide the next). A
month is an anomaly when its amortized cost is above the baseline by at least
``min_pct`` percent **and** by at least ``min_amount`` in its currency (defaults
20 % and 1,000: small lines move a lot in percent and matter little). Only
increases are reported.

Each anomaly carries the change breakdown against its **baseline month** (with
three months the median is one of them, so the breakdown covers exactly the
increase reported): usage, unit price, credits and adjustments, other, and the
services that changed most, from the query service. The explanation, like every
amount, comes from code, with fact ids. A rise that is mostly a one-off credit or
adjustment says so.

Only closed months are used: a month still open could look like a drop or a
spike that the close will undo.
"""

from __future__ import annotations

import os
import statistics
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from finops_agent.contracts import DataScope, Principal
from finops_agent.contracts.query import CompareSpec, QuerySpec

BASELINE_MONTHS = 3
JOB_PRINCIPAL = Principal(user_id="anomaly-detection-job", role="admin",
                          scope=DataScope(all_data=True))  # fmt: skip


@dataclass(frozen=True)
class AnomalySettings:
    min_pct: Decimal = Decimal("20")
    min_amount: Decimal = Decimal("1000")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AnomalySettings:
        env = os.environ if env is None else env
        return cls(
            min_pct=Decimal(env.get("FINOPS_ANOMALY_MIN_PCT") or "20"),
            min_amount=Decimal(env.get("FINOPS_ANOMALY_MIN_AMOUNT") or "1000"),
        )


def _months_back(period: str, count: int) -> list[str]:
    year, month = map(int, period.split("-"))
    months = []
    for _ in range(count):
        month -= 1
        if month == 0:
            year, month = year - 1, 12
        months.append(f"{year:04d}-{month:02d}")
    return list(reversed(months))


def is_anomaly(
    actual: Decimal, history: list[Decimal], settings: AnomalySettings
) -> tuple[bool, Decimal, Decimal, Decimal]:
    """(anomalous, baseline, increase, increase percent). Needs a full baseline."""
    if len(history) < BASELINE_MONTHS:
        return False, Decimal("0"), Decimal("0"), Decimal("0")
    baseline = Decimal(str(statistics.median(history)))
    increase = actual - baseline
    if baseline <= 0:
        pct = Decimal("100") if increase > 0 else Decimal("0")
    else:
        pct = (increase / baseline * 100).quantize(Decimal("0.1"), ROUND_HALF_UP)
    flagged = increase >= settings.min_amount and pct >= settings.min_pct
    return flagged, baseline, increase, pct


@dataclass
class DetectionReport:
    period: str | None = None
    checked: int = 0
    found: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)


def _latest_closed(query_service: Any, today: date) -> str | None:
    result = query_service.data_availability(JOB_PRINCIPAL, today)
    periods = [
        str(row.get("latest_closed_period"))
        for row in (result.rows or [])
        if row.get("latest_closed_period")
    ]
    # Every source must have closed the month: the earliest of their latest months.
    return min(periods) if periods else None


def _costs(query_service: Any, spec: QuerySpec, today: date) -> tuple[list[dict], list[str]]:
    result = query_service.query_cost(JOB_PRINCIPAL, spec, today)
    query_ids = list(result.provenance.query_ids) if result.provenance else []
    return (list(result.rows or []) if result.status == "ok" else []), query_ids


def detect(
    query_service: Any, store: Any, today: date, settings: AnomalySettings | None = None
) -> DetectionReport:
    settings = settings or AnomalySettings()
    report = DetectionReport()
    period = _latest_closed(query_service, today)
    if period is None:
        return report
    report.period = period
    months = _months_back(period, BASELINE_MONTHS) + [period]
    # Which projects had cost in the month, and in which department.
    projects, _ = _costs(
        query_service,
        QuerySpec(metric="effective_cost", period_start=period, period_end=period,
                  group_by=("project_id", "department_code")),
        today,
    )  # fmt: skip
    for row in projects:
        project, department = row.get("project_id"), row.get("department_code")
        if not project or project == "UNKNOWN":
            continue
        rows, query_ids = _costs(
            query_service,
            QuerySpec(metric="effective_cost", period_start=months[0], period_end=period,
                      group_by=("billing_period", "service"),
                      filters={"project_id": (project,)}),
            today,
        )  # fmt: skip
        # (service or None, currency) -> month -> amount
        series: dict[tuple[str | None, str], dict[str, Decimal]] = defaultdict(dict)
        for item in rows:
            amount = Decimal(str(item["value"]))
            currency, month = item["currency"], item["billing_period"]
            for service in (item.get("service"), None):
                key = (service, currency)
                series[key][month] = series[key].get(month, Decimal("0")) + amount
        for (service, currency), by_month in series.items():
            report.checked += 1
            history = [by_month[m] for m in months[:-1] if m in by_month]
            flagged, baseline, increase, pct = is_anomaly(
                by_month.get(period, Decimal("0")), history, settings
            )
            if not flagged:
                continue
            anomaly_id = f"{project}|{service or '*'}|{period}|{currency}"
            report.found.append(anomaly_id)
            baseline_month = next(m for m in months[:-1] if by_month.get(m) == baseline)
            explanation, fact_ids, more_ids = _explain(
                query_service, project, service, baseline_month, period, today
            )
            record = {
                "anomaly_id": anomaly_id,
                "project_id": project,
                "department_code": department,
                "service": service,
                "period": period,
                "currency": currency,
                "baseline": str(baseline.quantize(Decimal("0.01"))),
                "actual": str(by_month.get(period, Decimal("0")).quantize(Decimal("0.01"))),
                "increase": str(increase.quantize(Decimal("0.01"))),
                "increase_pct": str(pct),
                "explanation": explanation,
                "fact_ids": fact_ids,
                "query_ids": query_ids + more_ids,
            }
            if store.save_anomaly(record):
                report.new.append(anomaly_id)
    return report


def _explain(
    query_service: Any, project: str, service: str | None, prev: str, curr: str, today: date
) -> tuple[dict[str, Any], list[str], list[str]]:
    filters: dict[str, tuple[str, ...]] = {"project_id": (project,)}
    if service:
        filters["service"] = (service,)
    result = query_service.compare_periods(
        JOB_PRINCIPAL,
        CompareSpec(metric="effective_cost", period_prev=prev, period_curr=curr,
                    filters=filters, breakdown_by="service" if not service else None,
                    top_n=5),
        today,
    )  # fmt: skip
    if result.status != "ok":
        return {"status": result.status}, [], []
    data = result.model_dump(mode="json")
    explanation = {
        "compared_with": prev,
        "decomposition": data.get("decomposition", []),
        "one_off_items": data.get("one_off_items", []),
        "notes": data.get("notes", []),
        "top_changes": [
            {"name": fact["name"], "value": fact["value"], "fact_id": fact["fact_id"]}
            for fact in data.get("facts", [])
            if str(fact.get("name", "")).startswith("change for ")
        ],
    }
    query_ids = list(result.provenance.query_ids) if result.provenance else []
    return explanation, [fact["fact_id"] for fact in data.get("facts", [])], query_ids
