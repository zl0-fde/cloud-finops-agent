"""Turns checked candidates into proposal drafts, and applies a reviewer's decision.

Drafts are built by code from the assessments and the evidence, not written by a
model, so every figure in a draft is a fact the answer already cited.
"""

from __future__ import annotations

import hashlib
from typing import Any

from finops_agent.contracts.proposal import PolicyReference, ProposalDraft, ProposalEdit

_RISKS = {
    "idle_cleanup": (
        ["data on the resource is lost if the snapshot cannot be restored"],
        "restore the resource from the snapshot taken before it was deleted",
    ),
    "rightsize": (
        ["performance drops at peak demand after the resize"],
        "resize back to the current configuration inside the change window",
    ),
    "commitment": (
        ["the commitment is paid for whether or not the usage continues"],
        "a purchased commitment cannot be cancelled; it can only be left to expire",
    ),
}


def proposal_id_for(assessment: dict[str, Any]) -> str:
    """Stable for one recommendation, so the same proposal never makes two tickets."""
    key = "|".join(
        [
            assessment["recommendation_id"],
            assessment["resource_id"],
            assessment["recommended_action"],
        ]
    )
    return "PRO-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10].upper()


def build_drafts(evidence: dict[str, Any], params: dict[str, Any]) -> list[ProposalDraft]:
    facts = {fact["fact_id"]: fact for fact in evidence.get("facts", [])}
    drafts: list[ProposalDraft] = []
    for item in evidence.get("assessments", []):
        if item["verdict"] != "can_be_proposed":
            continue
        risks, rollback = _RISKS.get(item["recommendation_type"], ([], "not defined"))
        references = [
            PolicyReference(
                citation=passage["citation"],
                title=passage["title"],
                section=" > ".join(passage.get("section_path") or ()) or "document",
            )
            for passage in evidence.get("passages", [])
            if passage["document_id"] == item["policy_document"]
        ]
        utilization = facts.get(item.get("utilization_fact") or "")
        vendor = facts.get(item.get("vendor_saving_fact") or "")
        drafts.append(
            ProposalDraft(
                proposal_id=proposal_id_for(item),
                recommendation_id=item["recommendation_id"],
                project_id=params["project_id"],
                project_name=params.get("project_name"),
                department_code=params.get("department_code") or "",
                resource_id=item["resource_id"],
                environment=item["environment"],
                criticality=item["criticality"],
                current_configuration=item["current_configuration"],
                vendor_source=item["vendor_source"],
                vendor_action=item["recommended_action"],
                vendor_utilization_pct=str(utilization["value"]) if utilization else None,
                vendor_estimated_saving=str(vendor["value"]) if vendor else "0",
                proposed_action=(
                    f"{item['recommended_action']} ({item['recommended_configuration']})"
                    if item["recommended_configuration"]
                    else item["recommended_action"]
                ),
                scope=f"{item['resource_id']} in project {params['project_id']}",
                currency=item["currency"],
                estimated_net_monthly_saving=item.get("net_saving") or "0",
                assumptions=list(item["assumptions"]),
                fact_ids=[
                    fact_id
                    for fact_id in (
                        item.get("vendor_saving_fact"),
                        item.get("utilization_fact"),
                        item.get("coverage_fact"),
                        item.get("net_saving_fact"),
                    )
                    if fact_id
                ],
                policy_references=references,
                approval_required=item["approval_required"],
                approvers=list(item["approvers"]),
                change_class=item.get("change_class"),
                preconditions=list(item["preconditions"]),
                risks=risks,
                rollback=rollback,
            )
        )
    return drafts


def apply_edit(draft: ProposalDraft, edit: ProposalEdit) -> tuple[ProposalDraft, dict[str, Any]]:
    """Apply a reviewer's edit. Returns the new draft and the recorded change."""
    changes = {
        name: {"from": getattr(draft, name), "to": value}
        for name, value in edit.model_dump(exclude_none=True).items()
        if name != "note" and getattr(draft, name) != value
    }
    updated = draft.model_copy(update={name: change["to"] for name, change in changes.items()})
    if changes and "assumptions" in changes:
        # The estimate was computed under the original assumptions.
        updated.assumptions = [
            *updated.assumptions,
            "the reviewer changed the assumptions; the saving was not recalculated",
        ]
    return updated, {"changes": changes, "note": edit.note}


def ticket_arguments(draft: ProposalDraft) -> dict[str, Any]:
    return {
        "proposal_id": draft.proposal_id,
        "project_id": draft.project_id,
        "department_code": draft.department_code,
        "summary": f"[{draft.recommendation_id}] {draft.proposed_action}"[:255],
        "assignee": ", ".join(draft.approvers) or "operations team",
        "description": draft.model_dump(mode="json", exclude={"status", "ticket_key", "fact_ids"}),
    }
