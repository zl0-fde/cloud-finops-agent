"""The entry point the API and the hosted runtime call.

It does what must happen outside the graph: verify the access token, remove
sensitive text before anything is checkpointed, bind a thread to its owner, and
check authorization again when a paused thread resumes.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from langgraph.types import Command

from finops_agent.checks.guardrails import redact_sensitive
from finops_agent.graph.state import Dependencies, RunContext
from finops_agent.graph.workflow import build_graph
from finops_agent.identity.directory import NotAuthorized
from finops_agent.identity.tokens import JwtVerifier, VerifiedIdentity
from finops_agent.memory.user_memory import Preferences, UserMemory
from finops_agent.observability.logs import log_event
from finops_agent.observability.metrics import metrics
from finops_agent.observability.tracing import (
    content_enabled,
    current_trace_id,
    set_attributes,
    start_span,
)
from finops_agent.observability.usage import usage_summary
from finops_agent.runtime.guard import UsageGuard
from finops_agent.tools.gateway import Caller, ToolCall

_log = logging.getLogger("finops_agent.requests")


class NothingToResume(Exception):
    """The thread does not exist for this user or is not waiting for a reply."""


class TaskNotFound(Exception):
    pass


class NotAdmin(Exception):
    """The caller is signed in but is not an admin."""


class MemoryUnavailable(Exception):
    """This deployment runs without a memory store."""


class PreferenceRejected(Exception):
    """A preference could not be saved. The message is safe to show the user."""


@dataclass(frozen=True)
class AgentResponse:
    request_id: str
    thread_id: str
    status: str
    outcome: str | None
    intent: str | None
    answer: str | None
    clarification: dict[str, Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    facts: list[dict[str, Any]] = field(default_factory=list)
    query_ids: list[str] = field(default_factory=list)
    data_through: dict[str, str] = field(default_factory=dict)
    sources: list[dict[str, Any]] = field(default_factory=list)
    validation: dict[str, Any] = field(default_factory=dict)
    pending_action: dict[str, Any] | None = None
    proposals: list[dict[str, Any]] = field(default_factory=list)
    review: dict[str, Any] | None = None
    flags: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model_calls: list[dict[str, Any]] = field(default_factory=list)
    trace_id: str = ""
    versions: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)


class AgentService:
    def __init__(
        self,
        deps: Dependencies,
        verifier: JwtVerifier,
        checkpointer: Any,
        store: Any = None,
        guard: UsageGuard | None = None,
    ) -> None:
        """``store`` is the LangGraph Store for long-term memory; ``None`` runs without it.
        ``guard`` applies per-user rate and token limits; ``None`` applies none."""
        self._guard = guard
        self._deps = deps
        self._verifier = verifier
        self._graph = build_graph(deps, checkpointer, store)
        self._memory = UserMemory(store) if store is not None else None

    @property
    def graph(self) -> Any:
        return self._graph

    def verify(self, access_token: str) -> VerifiedIdentity:
        """Check a token without running anything. Raises ``InvalidToken``."""
        return self._verifier.verify(access_token)

    def versions(self) -> dict[str, Any]:
        return self._deps.versions()

    @staticmethod
    def _config(identity: VerifiedIdentity, thread_id: str) -> dict[str, Any]:
        # The checkpoint key includes the user, so one user can never continue
        # or read another user's thread, even with its thread_id.
        return {"configurable": {"thread_id": f"{identity.user_id}/{thread_id}"}}

    def ask(self, access_token: str, question: str, thread_id: str | None = None) -> AgentResponse:
        """Start a request. Raises ``InvalidToken`` if the token does not verify."""
        identity = self._verifier.verify(access_token)
        self._admit(identity)
        thread_id = thread_id or uuid.uuid4().hex
        request_id = f"req-{uuid.uuid4().hex[:12]}"
        redacted = redact_sensitive(question)
        context = RunContext(access_token, identity, request_id, thread_id)
        request = {
            "request": {
                "question": redacted.text,
                "redactions": [f"input_{kind}" for kind in redacted.kinds],
            }
        }
        return self._invoke("ask", request, self._config(identity, thread_id), context)

    def ask_stream(
        self, access_token: str, question: str, thread_id: str | None = None
    ) -> Iterator[tuple[str, Any]]:
        """Like ``ask``, but yields ``("progress", {"node": ...})`` as each step finishes
        and ends with ``("result", AgentResponse)``. The token is verified first."""
        identity = self._verifier.verify(access_token)
        self._admit(identity)
        thread_id = thread_id or uuid.uuid4().hex
        request_id = f"req-{uuid.uuid4().hex[:12]}"
        redacted = redact_sensitive(question)
        context = RunContext(access_token, identity, request_id, thread_id)
        config = self._config(identity, thread_id)
        request = {
            "request": {
                "question": redacted.text,
                "redactions": [f"input_{kind}" for kind in redacted.kinds],
            }
        }
        started = time.perf_counter()
        with start_span("finops.request", self._root_attributes("ask_stream", context)) as span:
            if content_enabled():
                span.set_attribute("input.value", redacted.text)
            interrupts: Any = None
            for chunk in self._graph.stream(
                request, config, context=context, stream_mode="updates"
            ):
                for node in chunk:
                    if node == "__interrupt__":
                        interrupts = chunk[node]
                        continue
                    yield "progress", {"node": node}
            state = dict(self._graph.get_state(config).values)
            if interrupts:
                state["__interrupt__"] = interrupts
            response = self._response(state, request_id, thread_id)
            self._finish_span(span, response, "ask_stream", started, self._guard, identity.user_id)
        yield "result", response

    def reply(self, access_token: str, thread_id: str, text: str) -> AgentResponse:
        """Answer a clarification question and resume the paused thread."""
        return self._resume(access_token, thread_id, "clarify", redact_sensitive(text).text)

    def review(self, access_token: str, thread_id: str, decision: dict[str, Any]) -> AgentResponse:
        """Submit or discard the proposal drafts a paused thread is waiting on.

        ``decision`` is ``{"action": "submit" | "discard", "proposal_ids": [...],
        "edits": {proposal_id: {"proposed_action": ..., "scope": ..., "assumptions": [...]}}}``.
        Only the thread's owner can resume it, and their access is checked again.
        """
        return self._resume(access_token, thread_id, "review", decision)

    def _resume(self, access_token: str, thread_id: str, node: str, value: Any) -> AgentResponse:
        identity = self._verifier.verify(access_token)
        self._admit(identity)
        config = self._config(identity, thread_id)
        snapshot = self._graph.get_state(config)
        if node not in snapshot.next:
            if node == "review" and not snapshot.values:
                expired = self._expire_orphaned_drafts(identity.user_id, thread_id)
                if expired is not None:
                    return expired
            raise NothingToResume(thread_id)
        request_id = snapshot.values["request_id"]
        store = self._deps.store
        # Permissions may have changed while the thread was paused: look them up again.
        try:
            principal = self._deps.directory.principal_for(identity)
        except NotAuthorized as exc:
            store.audit(request_id, identity.user_id, "workflow", "resume_denied", {})
            store.save_task(
                request_id=request_id,
                thread_id=thread_id,
                user_id=identity.user_id,
                status="denied",
                question=snapshot.values["request"]["question"],
                intent=snapshot.values.get("intent"),
                answer=f"Your account no longer has access to cost data: {exc}.",
            )
            return AgentResponse(
                request_id=request_id,
                thread_id=thread_id,
                status="denied",
                outcome="denied",
                intent=snapshot.values.get("intent"),
                answer=f"Your account no longer has access to cost data: {exc}.",
            )
        store.audit(request_id, identity.user_id, "workflow", "resumed", {"role": principal.role})
        context = RunContext(access_token, identity, request_id, thread_id)
        command = Command(
            resume=value,
            update={"auth": {**principal.model_dump(mode="json"), "authorized": True}},
        )
        earlier = snapshot.values.get("model_calls") or []
        counted = (
            sum(int(call.get("input_tokens") or 0) for call in earlier),
            sum(int(call.get("output_tokens") or 0) for call in earlier),
        )
        return self._invoke(f"resume_{node}", command, config, context, counted)

    def _expire_orphaned_drafts(self, user_id: str, thread_id: str) -> AgentResponse | None:
        """The checkpoint is gone but the store still holds this user's drafts.

        A session can end, or a runtime VM be replaced, while drafts wait for
        review. Without the checkpoint the review cannot resume safely, so the
        drafts are marked expired (no ticket can be raised from them) and the
        person is told to ask again, instead of getting a bare "nothing to resume".
        """
        store = self._deps.store
        task = store.latest_task_for_thread(thread_id)
        if task is None or task.get("user_id") != user_id:
            return None  # not this user's thread: say nothing about it
        drafts = [
            proposal
            for proposal in store.proposals_for(task["request_id"])
            if proposal["status"] == "draft" and proposal.get("user_id") == user_id
        ]
        if not drafts:
            return None
        ids = [proposal["proposal_id"] for proposal in drafts]
        for proposal_id in ids:
            store.update_proposal(proposal_id, status="expired")
        store.audit(
            task["request_id"],
            user_id,
            "workflow",
            "proposals_expired",
            {"proposal_ids": ids, "reason": "checkpoint_lost"},
        )
        answer = (
            f"The review of {', '.join(ids)} has expired: the session that was waiting for it "
            "is gone, so no ticket was raised. Ask the question again to get fresh drafts."
        )
        return AgentResponse(
            request_id=task["request_id"],
            thread_id=thread_id,
            status="expired",
            outcome="checkpoint_lost",
            intent=task.get("intent"),
            answer=answer,
            review={"action": "expired", "proposal_ids": ids},
            flags=["checkpoint_lost"],
        )

    # ------------------------------------------------------------------ limits

    def _admit(self, identity: VerifiedIdentity) -> None:
        """Raises ``LimitExceeded`` before any work if the user is over a limit."""
        if self._guard is not None:
            self._guard.admit(identity.user_id)

    # ------------------------------------------------------------------ tracing

    def _root_attributes(self, action: str, context: RunContext) -> dict[str, Any]:
        versions = self._deps.versions()
        return {
            "request_id": context.request_id,
            "request.action": action,
            "user.id": context.identity.user_id,
            "versions.bundle_id": versions.get("bundle_id"),
            "versions.prompt": versions.get("prompt_version"),
            "versions.catalog": versions.get("catalog_version"),
            "versions.index": versions.get("index_version"),
            "openinference.span.kind": "CHAIN",
        }

    @staticmethod
    def _finish_span(
        span: Any,
        response: AgentResponse,
        action: str = "ask",
        started: float | None = None,
        guard: UsageGuard | None = None,
        user_id: str | None = None,
        counted: tuple[int, int] = (0, 0),
    ) -> None:
        seconds = time.perf_counter() - started if started is not None else 0.0
        metrics().record_request(action, response.status, response.intent, seconds)
        if guard is not None and user_id:
            guard.record(
                user_id,
                max(0, int(response.usage.get("input_tokens", 0)) - counted[0]),
                max(0, int(response.usage.get("output_tokens", 0)) - counted[1]),
            )
        log_event(
            _log,
            "request finished",
            request_id=response.request_id,
            thread_id=response.thread_id,
            trace_id=response.trace_id or current_trace_id(),
            action=action,
            status=response.status,
            outcome=response.outcome,
            intent=response.intent,
            elapsed_ms=int(seconds * 1000),
            model_calls=response.usage.get("model_calls", 0),
            tool_calls=response.usage.get("tool_calls", 0),
            input_tokens=response.usage.get("input_tokens", 0),
            output_tokens=response.usage.get("output_tokens", 0),
        )
        set_attributes(
            span,
            {
                "request.status": response.status,
                "request.outcome": response.outcome,
                "request.intent": response.intent,
                "usage.input_tokens": response.usage.get("input_tokens", 0),
                "usage.output_tokens": response.usage.get("output_tokens", 0),
                "usage.model_calls": response.usage.get("model_calls", 0),
                "usage.tool_calls": response.usage.get("tool_calls", 0),
                "llm.token_count.prompt": response.usage.get("input_tokens", 0),
                "llm.token_count.completion": response.usage.get("output_tokens", 0),
            },
        )
        if content_enabled() and response.answer:
            # Demo switch only (FINOPS_TRACE_CONTENT): the answer is already redacted.
            span.set_attribute("output.value", response.answer)

    def _invoke(
        self,
        action: str,
        value: Any,
        config: dict[str, Any],
        context: RunContext,
        counted: tuple[int, int] = (0, 0),
    ) -> AgentResponse:
        """``counted``: tokens of a resumed thread already counted before it paused."""
        started = time.perf_counter()
        with start_span("finops.request", self._root_attributes(action, context)) as span:
            if content_enabled() and isinstance(value, dict):
                span.set_attribute("input.value", value["request"]["question"])
            state = self._graph.invoke(value, config, context=context)
            response = self._response(state, context.request_id, context.thread_id)
            response = AgentResponse(
                **{
                    **response.__dict__,
                    "trace_id": current_trace_id(),
                    "versions": self._deps.versions(),
                }
            )
            self._finish_span(
                span, response, action, started, self._guard, context.identity.user_id, counted
            )
        return response

    def task(self, access_token: str, request_id: str) -> dict[str, Any]:
        """A stored task with its evidence and audit trail, for its owner or an admin."""
        identity = self._verifier.verify(access_token)
        task = self._deps.store.get_task(request_id)
        if task is None or not self._may_read(identity, task["user_id"]):
            raise TaskNotFound(request_id)
        return {
            **task,
            "evidence": self._deps.store.evidence_for(request_id),
            "audit": self._deps.store.audit_for(request_id),
        }

    # ------------------------------------------------------------------- memory

    def _own_memory(self, access_token: str) -> tuple[UserMemory, VerifiedIdentity]:
        identity = self._verifier.verify(access_token)
        if self._memory is None:
            raise MemoryUnavailable()
        return self._memory, identity

    def memory(self, access_token: str) -> dict[str, Any]:
        """Everything remembered about the caller. There is no way to read another user's."""
        memory, identity = self._own_memory(access_token)
        return memory.view(identity.user_id)

    def set_preferences(
        self,
        access_token: str,
        *,
        default_project_id: str | None = None,
        default_cost_basis: str | None = None,
    ) -> dict[str, Any]:
        """Save the caller's usual project and default cost basis (``None`` clears one).

        A default project must be one the caller can see right now: it is looked
        up through the query service with their token, like a project in a question.
        """
        memory, identity = self._own_memory(access_token)
        request_id = f"req-{uuid.uuid4().hex[:12]}"
        if default_project_id is not None:
            # Raises NotAuthorized for a user with no access at all.
            self._deps.directory.principal_for(identity)
            outcome = self._deps.gateway.call(
                "intake",
                ToolCall(
                    f"call-{uuid.uuid4().hex[:8]}", "resolve_project", {"text": default_project_id}
                ),
                Caller(access_token, identity.user_id, request_id),
            )
            candidates = outcome.payload.get("candidates", [])
            if outcome.status != "ok" or not candidates:
                # The same message whether the project does not exist or is out of scope.
                raise PreferenceRejected(
                    "That project was not found among the projects you can see."
                )
            default_project_id = candidates[0]["project_id"]
        try:
            preferences = Preferences(
                default_project_id=default_project_id, default_cost_basis=default_cost_basis
            )
        except ValueError:
            raise PreferenceRejected("That is not a valid preference.") from None
        memory.set_preferences(identity.user_id, preferences)
        self._deps.store.audit(
            request_id,
            identity.user_id,
            "user",
            "preferences_saved",
            preferences.model_dump(mode="json"),
        )
        return memory.view(identity.user_id)

    def forget(self, access_token: str) -> dict[str, Any]:
        """Delete everything remembered about the caller."""
        memory, identity = self._own_memory(access_token)
        memory.forget(identity.user_id)
        self._deps.store.audit(
            f"req-{uuid.uuid4().hex[:12]}", identity.user_id, "user", "memory_deleted", {}
        )
        return memory.view(identity.user_id)

    # ---------------------------------------------------------- quality review

    def _admin(self, access_token: str) -> VerifiedIdentity:
        identity = self._verifier.verify(access_token)
        try:
            role = self._deps.directory.principal_for(identity).role
        except NotAuthorized:
            role = None
        if role != "admin":
            raise NotAdmin()
        return identity

    def reviews(self, access_token: str, status: str | None = "pending") -> list[dict[str, Any]]:
        """Answers in the quality review queue, with what a reviewer needs to grade them."""
        self._admin(access_token)
        store = self._deps.store
        items = []
        for review in store.reviews(status):
            task = store.get_task(review["request_id"]) or {}
            items.append(
                {
                    **review,
                    "question": task.get("question"),
                    "answer": task.get("answer"),
                    "intent": task.get("intent"),
                    "task_status": task.get("status"),
                    "versions": task.get("versions"),
                    "proposals": [
                        {key: proposal[key] for key in ("proposal_id", "status", "ticket_key")}
                        | {"draft": proposal["draft"]}
                        for proposal in store.proposals_for(review["request_id"])
                    ],
                }
            )
        return items

    # ------------------------------------------------------------ who, anomalies

    def me(self, access_token: str) -> dict[str, Any]:
        """The caller as the API sees them: id, role and data scope (no secret)."""
        identity = self._verifier.verify(access_token)
        principal = self._deps.directory.principal_for(identity)  # NotAuthorized: 403
        return {
            "user_id": identity.user_id,
            "role": principal.role,
            "is_admin": principal.role == "admin",
            "scope": {
                "all_data": principal.scope.all_data,
                "department_codes": list(principal.scope.department_codes),
                "project_ids": list(principal.scope.project_ids),
            },
        }

    def anomalies(self, access_token: str, status: str | None = "open") -> list[dict[str, Any]]:
        """Cost anomalies within the caller's data scope, newest month first."""
        identity = self._verifier.verify(access_token)
        scope = self._deps.directory.principal_for(identity).scope
        return [
            item
            for item in self._deps.store.anomalies(status)
            if scope.allows_project(item["project_id"], item.get("department_code"))
        ]

    def acknowledge_anomaly(self, access_token: str, anomaly_id: str, note: str = "") -> None:
        identity = self._verifier.verify(access_token)
        scope = self._deps.directory.principal_for(identity).scope
        visible = {
            item["anomaly_id"]
            for item in self._deps.store.anomalies(None)
            if scope.allows_project(item["project_id"], item.get("department_code"))
        }
        if anomaly_id not in visible:
            raise TaskNotFound(anomaly_id)  # the same answer whether missing or out of scope
        self._deps.store.acknowledge_anomaly(anomaly_id, identity.user_id, note)
        self._deps.store.audit(f"anomaly:{anomaly_id}"[:64], identity.user_id, "user",
                               "anomaly_acknowledged", {"anomaly_id": anomaly_id})  # fmt: skip

    def savings(self, access_token: str) -> dict[str, Any]:
        """What carried-out proposals saved, measured from the cost data (admins only).

        Totals are per currency: amounts in different currencies are never added.
        """
        self._admin(access_token)
        from decimal import Decimal

        items = self._deps.store.realisations()
        totals: dict[str, dict[str, str]] = {}
        for item in items:
            if item["status"] != "measured" or not item["currency"]:
                continue
            entry = totals.setdefault(
                item["currency"], {"estimated_monthly": "0", "actual_monthly": "0", "count": "0"}
            )
            # The estimate counts only when it is in the measured currency (then a
            # realisation ratio was computed).
            if item.get("realisation_pct") is not None and item.get("estimated_monthly"):
                entry["estimated_monthly"] = str(
                    Decimal(entry["estimated_monthly"]) + Decimal(item["estimated_monthly"])
                )
            entry["actual_monthly"] = str(
                Decimal(entry["actual_monthly"]) + Decimal(item["actual_monthly"])
            )
            entry["count"] = str(int(entry["count"]) + 1)
        return {"items": items, "totals_by_currency": totals}

    def grade(self, access_token: str, request_id: str, correct: bool, note: str = "") -> None:
        identity = self._admin(access_token)
        try:
            self._deps.store.decide_review(
                request_id, correct=correct, reviewer=identity.user_id, note=note
            )
        except KeyError:
            raise TaskNotFound(request_id) from None
        self._deps.store.audit(
            request_id,
            identity.user_id,
            "reviewer",
            "quality_review",
            {"verdict": "correct" if correct else "incorrect"},
        )

    def _may_read(self, identity: VerifiedIdentity, owner: str) -> bool:
        if identity.user_id == owner:
            return True
        try:
            return self._deps.directory.principal_for(identity).role == "admin"
        except NotAuthorized:
            return False

    @staticmethod
    def _response(state: dict[str, Any], request_id: str, thread_id: str) -> AgentResponse:
        evidence = state.get("evidence") or {}
        waiting = bool(state.get("__interrupt__"))
        reviewing = waiting and state.get("status") == "waiting_for_review"
        if reviewing:
            status = "waiting_for_review"
        elif waiting:
            status = "waiting_for_input"
        else:
            status = state.get("status", "failed")
        return AgentResponse(
            request_id=request_id,
            thread_id=thread_id,
            status=status,
            outcome=None if waiting and not reviewing else state.get("outcome"),
            intent=state.get("intent"),
            # While drafts wait for review the checked answer is shown with them.
            answer=None if waiting and not reviewing else state.get("answer"),
            clarification=state.get("clarification") if waiting and not reviewing else None,
            proposals=state.get("proposals") or [],
            review=state.get("review"),
            params=state.get("params") or {},
            facts=evidence.get("facts", []),
            query_ids=evidence.get("query_ids", []),
            data_through=evidence.get("data_through", {}),
            sources=[
                {key: value for key, value in passage.items() if key != "text"}
                for passage in evidence.get("passages", [])
            ],
            validation=state.get("validation") or {},
            pending_action=state.get("pending_action"),
            flags=state.get("flags", []),
            tool_calls=[
                {
                    **{
                        key: item[key] for key in ("call_id", "agent", "tool", "status", "category")
                    },
                    "requested_by": item.get("requested_by", "model"),
                }
                for item in state.get("tool_executions", [])
            ],
            model_calls=state.get("model_calls", []),
            trace_id=state.get("trace_id", ""),
            usage=usage_summary(state.get("model_calls", []), state.get("tool_executions", [])),
        )
