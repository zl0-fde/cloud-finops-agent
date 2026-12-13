"""The shared state of one conversation thread, and what a run needs around it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from finops_agent.agents.reasoner import ModelRouter
from finops_agent.clock import Clock
from finops_agent.identity.directory import PermissionDirectory
from finops_agent.identity.tokens import VerifiedIdentity
from finops_agent.persistence.store import Store
from finops_agent.tools.gateway import ToolGateway


class AgentState(TypedDict, total=False):
    """Checkpointed after every node. Holds summaries and references, not bulk data.

    The access token is never part of the state: it travels in ``RunContext``,
    which is not checkpointed.
    """

    request_id: str
    trace_id: str
    request: dict[str, Any]  # the redacted question and redaction notes
    auth: dict[str, Any]  # user, role and data scope from the access-grant table
    status: str  # running | waiting_for_input | waiting_for_review | completed | failed | ...
    outcome: str | None
    intent: str | None
    entities: dict[str, Any]  # what triage extracted from the question
    params: dict[str, Any]  # parameters resolved for this request
    confirmed_params: dict[str, Any]  # parameters confirmed earlier in the thread
    missing_fields: list[str]
    clarification: dict[str, Any] | None
    clarification_rounds: int
    plan: list[dict[str, Any]]
    tool_executions: list[dict[str, Any]]
    agent_results: dict[str, Any]
    evidence: dict[str, Any]
    validation: dict[str, Any]
    pending_action: dict[str, Any] | None
    approval_status: str | None
    proposals: list[dict[str, Any]]  # drafts written for this request, with their status
    review: dict[str, Any] | None  # the reviewer's decision and its result
    answer: str | None
    answer_source: str | None  # model | code | fallback
    model_calls: list[dict[str, Any]]
    flags: list[str]


@dataclass(frozen=True)
class RunContext:
    """Per-invocation values that must not be stored: the token and who it belongs to."""

    access_token: str
    identity: VerifiedIdentity
    request_id: str
    thread_id: str


@dataclass(frozen=True)
class Limits:
    global_tool_calls: int = 8
    per_agent_tool_calls: int = 6
    corrections_per_agent: int = 1
    max_clarifications: int = 3
    supervisor_rounds: int = 3


@dataclass(frozen=True)
class Dependencies:
    gateway: ToolGateway
    router: ModelRouter
    store: Store
    directory: PermissionDirectory
    clock: Clock
    limits: Limits = Limits()
    # The versions this deployment answers with: prompts, models, catalog, index, rules.
    versions: Callable[[], dict[str, Any]] = field(default=lambda: {})
