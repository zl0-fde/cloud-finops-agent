"""Proposal drafts and the human review that decides whether a ticket is raised.

A draft is written by code from checked evidence. It commits nobody. A ticket is
raised only after the person reviewing it submits it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ProposalStatus = Literal["draft", "submitted", "discarded", "failed"]


class PolicyReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    citation: str  # e.g. "POL-OPS-005 v1.1"
    title: str
    section: str


class ProposalDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    recommendation_id: str
    project_id: str
    project_name: str | None = None
    department_code: str
    # Resource and current state
    resource_id: str
    environment: str
    criticality: str
    current_configuration: str
    # The vendor recommendation it is based on
    vendor_source: str
    vendor_action: str
    vendor_utilization_pct: str | None = None
    vendor_estimated_saving: str
    # What is proposed and what it is worth
    proposed_action: str
    scope: str
    currency: str
    estimated_net_monthly_saving: str
    saving_basis: str = "amortized basis (effective cost)"
    assumptions: list[str] = Field(default_factory=list)
    fact_ids: list[str] = Field(default_factory=list)
    # Policy and compliance
    policy_references: list[PolicyReference] = Field(default_factory=list)
    approval_required: bool = True
    approvers: list[str] = Field(default_factory=list)
    change_class: str | None = None
    preconditions: list[str] = Field(default_factory=list)
    # Risks and rollback
    risks: list[str] = Field(default_factory=list)
    rollback: str
    status: ProposalStatus = "draft"
    ticket_key: str | None = None


class ProposalEdit(BaseModel):
    """What a reviewer may change. Figures, approvers and policy checks are not editable."""

    model_config = ConfigDict(extra="forbid")

    proposed_action: str | None = Field(default=None, min_length=3, max_length=500)
    scope: str | None = Field(default=None, min_length=3, max_length=500)
    assumptions: list[str] | None = Field(default=None, max_length=10)
    note: str | None = Field(default=None, max_length=500)


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["submit", "discard"]
    proposal_ids: list[str] = Field(
        default_factory=list, description="Drafts this decision applies to; empty means all"
    )
    edits: dict[str, ProposalEdit] = Field(default_factory=dict)


class TicketResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # "no_data": a status lookup found no ticket for the proposal.
    status: Literal["ok", "no_data", "denied", "invalid_request", "error"]
    ticket_key: str | None = None
    duplicate: bool = False
    assignee: str | None = None
    reporter: str | None = None
    error_code: str | None = None
    message: str | None = None
