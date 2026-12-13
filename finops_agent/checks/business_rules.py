"""Can a vendor recommendation be done here, and would it really save money?

A vendor recommendation says what the provider's tooling sees: utilization and
an estimated saving. Whether it can be done, and what it is worth to this
project, depends on things the vendor does not know. These checks are code, so
they give the same result every time and a model cannot talk past them:

- Can it change? Environment and criticality decide the change class and the
  approvers; a critical production resource is blocked until its conditions
  are met (POL-OPS-004 section 3).
- Is the project still running? A commitment for a project that ends inside the
  term is not applicable (POL-FIN-003 v2.0 section 5); a resource of a project
  that ends within 3 months is not rightsized (POL-OPS-005 section 3).
- Would it save money? The net saving is the vendor estimate on the amortized
  basis less the share already covered by commitments that apply to that
  service (POL-OPS-005 section 3).
- Every purchase needs approval (POL-FIN-003 v2.0 section 3).

Each check names the policy it implements. The policy agent retrieves those
documents so the answer can cite the version in force.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from finops_agent.contracts.money import round_cents, to_decimal

Verdict = Literal["can_be_proposed", "blocked", "not_applicable"]
VERDICT_LABEL: dict[str, str] = {
    "can_be_proposed": "can be proposed for approval",
    "blocked": "blocked until its conditions are met",
    "not_applicable": "not applicable",
}

# Which services a commitment type can cover. A Compute Savings Plan does not
# cover a managed database, so it does not reduce a database rightsizing saving.
# Changes whenever a rule changes, so answers can be traced to the rules they used.
RULES_VERSION = "2026.11.1"

COMMITMENT_COVERS: dict[str, frozenset[str]] = {
    "savings_plan": frozenset({"Amazon EC2", "AWS Lambda", "AWS Fargate"}),
    "reservation": frozenset({"Virtual Machines"}),
}
RIGHTSIZE_MIN_REMAINING_MONTHS = 3

_POLICY_QUERIES = {
    "commitment": "Who approves a commitment purchase and how is the usage baseline sized?",
    "rightsize_critical": "Rules for a cost-driven change to a critical production resource",
    "rightsize": "Who approves a change to a production resource and when is the change window?",
    "idle_cleanup": "What must be done before an idle resource is deleted?",
}
_POLICY_DOCUMENT = {
    "commitment": "POL-FIN-003",
    "rightsize_critical": "POL-OPS-004",
    "rightsize": "POL-OPS-004",
    "idle_cleanup": "POL-OPS-005",
}
_CHANGE_CLASS = {
    ("prod", "critical"): ("major change", ("service owner", "clinical lead of the service",
                                            "Change Advisory Board")),
    ("prod", "high"): ("normal change", ("service owner", "Change Advisory Board")),
    ("prod", "normal"): ("standard change", ("service owner",)),
}  # fmt: skip
_CRITICAL_PRECONDITIONS = (
    "the service owner and the clinical lead confirm in writing that the smaller size "
    "meets peak demand and failover",
    "the Change Advisory Board approves it as a major change",
    "a tested backup less than 24 hours old exists",
    "a rollback plan fits inside the change window",
    "the change is made in an approved change window",
)


@dataclass
class Assessment:
    recommendation_id: str
    recommendation_type: str
    resource_id: str
    environment: str
    criticality: str
    recommended_action: str
    currency: str
    verdict: Verdict
    vendor_source: str = ""
    current_configuration: str = ""
    recommended_configuration: str = ""
    reasons: list[str] = field(default_factory=list)
    preconditions: list[str] = field(default_factory=list)
    approvers: list[str] = field(default_factory=list)
    change_class: str | None = None
    approval_required: bool = True
    vendor_saving_fact: str | None = None
    utilization_fact: str | None = None
    coverage_fact: str | None = None
    net_saving_fact: str | None = None
    net_saving: str | None = None
    assumptions: list[str] = field(default_factory=list)
    priority: Literal["high", "normal"] = "normal"
    policy_document: str = ""
    policy_query: str = ""

    def as_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        data["verdict_label"] = VERDICT_LABEL[self.verdict]
        return data


def _months_between(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + (end.month - start.month)


def _add_months(day: date, months: int) -> date:
    year, month = divmod(day.month - 1 + months, 12)
    return date(day.year + year, month + 1, min(day.day, 28))


def _fact_index(facts: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Facts by (name, recommendation_id or commitment_id|account_id)."""
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for fact in facts:
        dimensions = fact.get("dimensions") or {}
        key = dimensions.get("recommendation_id") or "|".join(
            [dimensions.get("commitment_id", ""), dimensions.get("account_id", "")]
        )
        index[(fact["name"], key)] = fact
    return index


def assess_recommendations(
    candidates: list[dict[str, Any]],
    candidate_facts: list[dict[str, Any]],
    *,
    project: dict[str, Any] | None,
    project_checked: bool,
    budgets: list[dict[str, Any]],
    coverage: list[dict[str, Any]],
    coverage_facts: list[dict[str, Any]],
    coverage_checked: bool,
    as_of: date,
) -> tuple[list[Assessment], list[dict[str, Any]]]:
    """Assess each recommendation. Returns the assessments and the facts they derive.

    A derived fact (a net saving) is computed here with exact decimals and gets
    its own fact id, so an answer can cite it like a queried figure.

    ``project_checked`` and ``coverage_checked`` say whether the project's lifecycle
    and the commitment coverage were actually looked up. They have no default on
    purpose: a missing end date or coverage must never read as "no constraint".
    Commitments and rightsizing depend on both, so without them they are blocked
    and get no net saving.
    """
    facts = _fact_index(candidate_facts)
    coverage_index = _fact_index(coverage_facts)
    derived: list[dict[str, Any]] = []
    call_id = uuid.uuid4().hex[:8]
    over_budget = any(item.get("over_budget") for item in budgets)
    end_date = (
        date.fromisoformat(project["end_date"]) if project and project.get("end_date") else None
    )

    def derive(name: str, value: Decimal, unit: str, recommendation_id: str) -> str:
        fact_id = f"fact-{call_id}-{len(derived) + 1:02d}"
        derived.append(
            {
                "fact_id": fact_id,
                "name": name,
                "value": str(value),
                "unit": unit,
                "metric": "effective_cost",
                "period": None,
                "dimensions": {"recommendation_id": recommendation_id},
                "query_id": f"rule:{recommendation_id}",
            }
        )
        return fact_id

    assessments: list[Assessment] = []
    for row in candidates:
        kind = row["recommendation_type"]
        environment = row.get("environment") or "unknown"
        criticality = row.get("criticality") or "unknown"
        rec_id = row["recommendation_id"]
        saving_fact = facts.get(("vendor estimated monthly savings", rec_id))
        utilization_fact = facts.get(("p95 utilization", rec_id))
        rule = "rightsize_critical" if kind == "rightsize" and criticality == "critical" else kind
        item = Assessment(
            recommendation_id=rec_id,
            recommendation_type=kind,
            resource_id=row["resource_id"],
            environment=environment,
            criticality=criticality,
            recommended_action=row["recommended_action"],
            currency=row["currency"],
            verdict="can_be_proposed",
            vendor_source=row.get("source") or "",
            current_configuration=row.get("current_configuration") or "",
            recommended_configuration=row.get("recommended_configuration") or "",
            vendor_saving_fact=saving_fact["fact_id"] if saving_fact else None,
            utilization_fact=utilization_fact["fact_id"] if utilization_fact else None,
            priority="high" if over_budget else "normal",
            policy_document=_POLICY_DOCUMENT.get(rule, ""),
            policy_query=_POLICY_QUERIES.get(rule, ""),
        )

        # --------------------------------------------- can it change at all?
        if kind == "commitment":
            item.approvers = ["approver named by the commitment purchase policy for the amount"]
            item.preconditions += [
                "size it on the steady usage baseline of the last 3 closed months, "
                "excluding temporary workloads and usage already covered",
                "a forecast utilization over the whole term that meets the policy minimum",
            ]
            term = int(row.get("commitment_term_months") or 0)
            generated = date.fromisoformat(row["generated_date"])
            if end_date and term and end_date < _add_months(generated, term):
                item.verdict = "not_applicable"
                item.reasons.append(
                    f"the project ends on {end_date.isoformat()}, before the {term}-month "
                    "term would end, so its usage does not justify a commitment"
                )
        elif kind in ("rightsize", "idle_cleanup"):
            change_class, approvers = _CHANGE_CLASS.get(
                (environment, criticality), ("non-production change", ("project owner",))
            )
            item.change_class = change_class
            item.approvers = list(approvers)
            if kind == "rightsize" and utilization_fact is None:
                item.verdict = "not_applicable"
                item.reasons.append("the recommendation has no utilization evidence")
            if kind == "rightsize" and environment == "prod" and criticality == "critical":
                item.verdict = "blocked"
                item.reasons.append(
                    "it is a critical production resource: low utilization alone does not "
                    "justify a change"
                )
                item.preconditions += list(_CRITICAL_PRECONDITIONS)
            if kind == "idle_cleanup":
                item.preconditions.append("take a snapshot first and keep it for 30 days")
            if (
                kind == "rightsize"
                and end_date
                and _months_between(as_of, end_date) < RIGHTSIZE_MIN_REMAINING_MONTHS
            ):
                item.verdict = "not_applicable"
                item.reasons.append(
                    f"the project ends on {end_date.isoformat()}, within "
                    f"{RIGHTSIZE_MIN_REMAINING_MONTHS} months"
                )
        else:
            item.verdict = "not_applicable"
            item.reasons.append(f"recommendation type {kind!r} has no rule")

        # ------------------------------------- was the evidence actually looked up?
        needs_evidence = kind in ("commitment", "rightsize")
        missing = [
            label
            for label, checked in (
                ("the project's end date and budget", project_checked),
                ("the existing commitment coverage", coverage_checked),
            )
            if needs_evidence and not checked
        ]
        if missing and item.verdict == "can_be_proposed":
            item.verdict = "blocked"
        if missing:
            item.reasons.append(f"{' and '.join(missing)} could not be checked in this request")

        # ------------------------------------------- what would it really save?
        if saving_fact is not None and not missing:
            gross = to_decimal(saving_fact["value"])
            covered = Decimal("0")
            if kind in ("commitment", "rightsize"):
                for commitment in coverage:
                    services = COMMITMENT_COVERS.get(commitment["commitment_type"], frozenset())
                    if commitment["account_id"] != row["account_id"]:
                        continue
                    if row.get("service") not in services:
                        continue
                    if commitment["currency"] != row["currency"]:
                        continue
                    share = to_decimal(commitment["coverage_pct"])
                    if share > covered:
                        covered = share
                        fact = coverage_index.get(
                            (
                                "commitment coverage",
                                f"{commitment['commitment_id']}|{commitment['account_id']}",
                            )
                        )
                        item.coverage_fact = fact["fact_id"] if fact else None
            net = round_cents(gross * (Decimal(100) - covered) / Decimal(100))
            item.net_saving = str(net)
            item.net_saving_fact = derive(
                "estimated net monthly saving", net, row["currency"], rec_id
            )
            item.assumptions.append(
                "vendor estimate taken as the amortized-basis saving"
                + (
                    f", less the {covered}% of this usage already covered by a commitment"
                    if covered
                    else "; no commitment covers this service on this account"
                )
            )
        if over_budget and item.verdict == "can_be_proposed":
            item.reasons.append("the project is over its monthly budget, so it is listed first")
        assessments.append(item)

    order = {"can_be_proposed": 0, "blocked": 1, "not_applicable": 2}
    assessments.sort(key=lambda item: (order[item.verdict], -to_decimal(item.net_saving or 0)))
    return assessments, derived
