"""The main graph.

authenticate → input_guardrail → understand → validate → plan → execute_tools
→ merge_evidence → analyze → validate_evidence → risk_check → response_guardrail
→ audit

Models are used in three places only: reading the question (understand),
choosing a tool call (execute_tools) and wording the answer (analyze). Every
other step is code: periods, cost basis, permissions, budgets and the checks on
the written answer.

Three kinds of question are answered here. Cost questions go to the cost
analysis agent, which calls the query service. Policy questions go to the policy
agent, which can only search the document store and must cite the document
version. Optimization questions go to the supervisor, which dispatches the cost,
optimization and policy specialists in rounds: specialists in one round do not
depend on each other and their tool calls run side by side.
"""

from __future__ import annotations

import inspect
import json
import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import interrupt
from pydantic import ValidationError

from finops_agent.agents.prompts import PROMPT_VERSION
from finops_agent.agents.reasoner import (
    DraftAnswer,
    SupervisorDecision,
    ToolDecision,
    Triage,
    structured_call,
)
from finops_agent.checks.business_rules import assess_recommendations
from finops_agent.checks.citations import (
    passages_listing,
    validate_combined_answer,
    validate_policy_answer,
)
from finops_agent.checks.evidence import facts_table, validate_answer
from finops_agent.checks.grounding import grounding_violations
from finops_agent.checks.guardrails import check_input, check_output, looks_like_injection
from finops_agent.contracts.proposal import ProposalDraft, ReviewDecision
from finops_agent.graph.proposals import apply_edit, build_drafts, ticket_arguments
from finops_agent.graph.state import AgentState, Dependencies, RunContext
from finops_agent.identity.directory import NotAuthorized
from finops_agent.memory.user_memory import UserMemory
from finops_agent.notifications.service import notify_ticket_raised
from finops_agent.observability.tracing import current_trace_id, set_attributes, start_span
from finops_agent.query_service.cost_basis import BASIS_LABEL, resolve_cost_basis
from finops_agent.query_service.periods import (
    business_today,
    month_bounds,
    previous_period,
    resolve_period_phrase,
)
from finops_agent.tools.gateway import Caller, ToolCall, ToolOutcome

_BASIS_REASON = {
    "wording": "the wording of your question was read as the {label}",
    "user_default": "your saved default, the {label}, was applied",
    "role_default": "the default for your role, the {label}, was applied",
    "previous_turn": "the {label} from earlier in this conversation was kept",
}
_UNSUPPORTED: dict[str, str] = {}

# A question that asks why a cost changed AND how to save money is an optimization
# question: that path runs the cost specialist on the change as well. Seen with
# Claude Sonnet 4.6: "Why did X cost go up last month and how can we optimize it?"
# was triaged as cost_change, so the optimization and policy checks never ran.
# Kept narrow on purpose: "why did it reduce" is a change, and a Savings Plan is
# a product name, not a request to save.
_ASKS_TO_SAVE = re.compile(
    r"optimi[sz]|\bsav(?:e|ing)\b(?! plans?)|\bsavings\b(?! plans?)|rightsiz"
    r"|\bcut (?:the |our )?(?:cost|spend)|how (?:can|could|should|do) (?:we|i) "
    r"(?:reduce|lower|cut)\b",
    re.I,
)
_COST_INTENTS = ("simple_lookup", "cost_change")
# The model task each specialist uses to pick its next tool call.
_TOOL_TASK = {
    "cost_analysis": "choose_tool",
    "policy": "policy_search",
    "optimization": "optimization_tool",
}
# What the supervisor may ask each specialist to do.
_OBJECTIVES = {
    "cost_analysis": frozenset({"change"}),
    "optimization": frozenset({"candidates"}),
    "policy": frozenset({"policy"}),
}
_SINGLE_STEP = ("total", "change", "policy", "allocation")
# A cost question about shared cost and its allocation (POL-FIN-007) rather than the
# project's own (direct) cost. Decided here, in code, not by the model.
_ASKS_ALLOCATION = re.compile(
    r"fully[- ]loaded|shared cost|allocat|overhead|share of (?:the )?(?:shared|common)", re.I
)
_PASSAGE_FIELDS = (
    "passage_id",
    "document_id",
    "version",
    "title",
    "doc_type",
    "section_path",
    "effective_from",
    "effective_to",
    "citation",
    "text",
)
_FILLER = {"the", "one", "project", "at", "in", "of", "for", "from", "please", "i", "mean"}
# Replies to "should I look at the project you usually ask about?".
_YES = re.compile(
    r"(?:yes|yep|yeah|y|ok|okay|sure|correct|right|that one|that project|go ahead|please do)"
    r"(?:[ ,]+(?:please|thanks|that one|that project|go ahead))*[.! ]*",
    re.I,
)
_NO = re.compile(
    r"(?:no|nope|n|neither|none|not that one|no project|all|all of them|everything|all projects)"
    r"(?:[ ,]+(?:thanks|thank you))*[.! ]*",
    re.I,
)
_PROJECT_CODE = re.compile(r"\bPRJ-[A-Za-z0-9-]+\b", re.I)
# How many remembered projects are checked and offered. Each check is one tool
# call from the request's budget, so the list is kept short.
_MAX_SUGGESTIONS = 2
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_MAX_ROWS_IN_STATE = 20
_STEP_NAMES = {
    "cost_analysis": "the cost analysis",
    "optimization": "the optimization review",
    "policy": "the policy search",
}


def _unfinished_steps(state: Any) -> str:
    """The specialist steps that stopped because the tool call budget ran out."""
    steps = [
        f"{_STEP_NAMES.get(agent, agent)} ({item.get('objective')})"
        for agent, item in (state.get("agent_results") or {}).items()
        if isinstance(item, dict)
        and str(item.get("stop_reason") or "").endswith("budget_exhausted")
    ]
    return ", ".join(steps)


def _compact(outcome: ToolOutcome, agent: str) -> dict[str, Any]:
    """A tool outcome as stored in state: results and references, without SQL text."""
    payload = dict(outcome.payload)
    provenance = dict(payload.get("provenance") or {})
    provenance.pop("sql", None)
    payload["provenance"] = provenance
    payload["rows"] = list(payload.get("rows") or [])[:_MAX_ROWS_IN_STATE]
    return {
        "call_id": outcome.call_id,
        "agent": agent,
        "tool": outcome.tool,
        "arguments": outcome.arguments,
        "status": outcome.status,
        "category": outcome.category,
        "message": outcome.message,
        "attempts": outcome.attempts,
        "elapsed_ms": outcome.elapsed_ms,
        "payload": payload,
    }


def _calls_by(state: AgentState, agent: str | None = None) -> int:
    executions = state.get("tool_executions", [])
    return sum(1 for item in executions if agent is None or item["agent"] == agent)


def _pick_candidate(reply: str, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Match a clarification reply to exactly one offered candidate, or none."""
    text = " ".join(reply.lower().split())
    for candidate in candidates:
        if (
            candidate["project_id"].lower() in text.split()
            or candidate["project_id"].lower() == text
        ):
            return candidate
    number = re.fullmatch(r"(?:option |number |#)?(\d)", text)
    index = (
        int(number.group(1))
        if number
        else next(
            (value for word, value in _ORDINALS.items() if re.search(rf"\b{word}\b", text)), None
        )
    )
    if index is not None and 1 <= index <= len(candidates):
        return candidates[index - 1]
    # Otherwise the reply must describe exactly one candidate, e.g. by its institution.
    words = [word for word in re.findall(r"[a-z0-9-]+", text) if word not in _FILLER]
    if not words:
        return None
    matches = [
        candidate
        for candidate in candidates
        if all(
            word in " ".join(str(value).lower() for value in candidate.values()) for word in words
        )
    ]
    return matches[0] if len(matches) == 1 else None


def _suggestion_question(offered: list[dict[str, Any]]) -> str:
    """How a remembered project is offered. It names the project and never an amount."""
    if len(offered) == 1:
        item = offered[0]
        lead = (
            "Your default project is"
            if item.get("remembered_as") == "default_project"
            else "You often ask about"
        )
        return (
            f"{lead} {item['project_id']} ({item['project_name']}). Should I look at that "
            "project? Reply yes, or name another project."
        )
    listing = "; ".join(
        f"{index}. {item['project_id']} ({item['project_name']})"
        for index, item in enumerate(offered, start=1)
    )
    return (
        f"Which project do you mean? You usually ask about: {listing}. "
        "Reply with a number, or name another project."
    )


def _traced(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run a node inside its own span, keeping the node's signature for LangGraph."""
    takes_runtime = "runtime" in inspect.signature(fn).parameters

    def run(state: AgentState, runtime: Runtime[RunContext] | None) -> Any:
        request_id = runtime.context.request_id if runtime else state.get("request_id")
        with start_span(f"node.{name}", {"graph.node": name, "request_id": request_id}) as span:
            update = fn(state, runtime) if takes_runtime else fn(state)
            if isinstance(update, dict):
                set_attributes(
                    span,
                    {
                        "state.status": update.get("status"),
                        "state.outcome": update.get("outcome"),
                        "state.intent": update.get("intent"),
                    },
                )
            return update

    if takes_runtime:

        def node_with_runtime(state: AgentState, runtime: Runtime[RunContext]) -> Any:
            return run(state, runtime)

        node_with_runtime.__name__ = name
        return node_with_runtime

    def node(state: AgentState) -> Any:
        return run(state, None)

    node.__name__ = name
    return node


def build_graph(deps: Dependencies, checkpointer: Any, store: Any = None) -> Any:
    """Compile the main graph.

    ``store`` is the LangGraph Store that holds long-term memory (see
    ``finops_agent/memory``); nodes reach it as ``runtime.store``. Without one the
    agent runs exactly as before, with nothing remembered between threads.
    """
    memory_store = store
    store, gateway, router, limits = deps.store, deps.gateway, deps.router, deps.limits

    def memory_of(runtime: Runtime[RunContext]) -> UserMemory | None:
        return UserMemory(runtime.store) if runtime.store is not None else None

    def caller(runtime: Runtime[RunContext]) -> Caller:
        context = runtime.context
        return Caller(context.access_token, context.identity.user_id, context.request_id)

    def save_task(state: AgentState, runtime: Runtime[RunContext], **changes: Any) -> None:
        merged = {**state, **changes}
        store.save_task(
            request_id=runtime.context.request_id,
            thread_id=runtime.context.thread_id,
            user_id=runtime.context.identity.user_id,
            status=merged.get("status", "running"),
            question=merged["request"]["question"],
            intent=merged.get("intent"),
            answer=merged.get("answer"),
            versions={
                "prompt_version": PROMPT_VERSION,
                "models": router.model_ids(),
                **deps.versions(),
            },
            project_id=(merged.get("params") or {}).get("project_id"),
        )

    # ------------------------------------------------------------ authenticate

    def authenticate(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        """Look up what the verified user may see. The token was checked before the graph ran."""
        context = runtime.context
        fresh: dict[str, Any] = {
            "request_id": context.request_id,
            "trace_id": current_trace_id() or uuid.uuid4().hex,
            "status": "running",
            "outcome": None,
            "intent": None,
            "entities": {},
            "params": {},
            "missing_fields": [],
            "clarification": None,
            "clarification_rounds": 0,
            "plan": [],
            "tool_executions": [],
            "agent_results": {},
            "evidence": {},
            "validation": {},
            "pending_action": None,
            "approval_status": None,
            "proposals": [],
            "review": None,
            "answer": None,
            "answer_source": None,
            "model_calls": [],
            "flags": list(state["request"].get("redactions", [])),
        }
        try:
            principal = deps.directory.principal_for(context.identity)
        except NotAuthorized as exc:
            fresh.update(
                status="denied",
                outcome="denied",
                auth={"user_id": context.identity.user_id, "authorized": False},
                answer=f"Your account has no access to cost data: {exc}.",
                answer_source="code",
            )
            return fresh
        fresh["auth"] = {**principal.model_dump(mode="json"), "authorized": True}
        save_task({**state, **fresh}, runtime)
        store.audit(
            context.request_id,
            principal.user_id,
            "workflow",
            "request_received",
            {"role": principal.role, "thread_id": context.thread_id},
        )
        return fresh

    # --------------------------------------------------------- input_guardrail

    def input_guardrail(state: AgentState) -> dict[str, Any]:
        check = check_input(state["request"]["question"])
        flags = [*state.get("flags", []), *check.flags]
        if not check.allowed:
            return {
                "status": "rejected",
                "outcome": "rejected",
                "answer": check.reason,
                "answer_source": "code",
                "flags": flags,
            }
        return {"flags": flags}

    # -------------------------------------------------------------- understand

    def understand(state: AgentState) -> dict[str, Any]:
        """Triage: classify the question and extract its parameters as written."""
        today = business_today(deps.clock())
        payload = {
            "question": state["request"]["question"],
            "today": today.isoformat(),
            "known_parameters": state.get("confirmed_params") or {},
        }
        triage, calls = structured_call(
            router, "triage", "triage", payload, Triage, fallback_node="escalation"
        )
        if triage is not None and not triage.confident and calls[-1]["node"] == "triage":
            # The small model was not sure: the larger model decides.
            second, more = structured_call(router, "escalation", "triage", payload, Triage)
            calls += more
            triage = second or triage
        model_calls = [*state.get("model_calls", []), *calls]
        if triage is None:
            return {
                "model_calls": model_calls,
                "status": "failed",
                "outcome": "not_understood",
                "answer": "I could not read that question reliably. Please rephrase it.",
                "answer_source": "code",
            }
        intent = triage.intent
        flags = list(state.get("flags", []))
        if intent == "cost_change" and _ASKS_TO_SAVE.search(state["request"]["question"]):
            intent = "optimization"
            flags.append("intent_widened:cost_change->optimization")
        update: dict[str, Any] = {
            "model_calls": model_calls,
            "intent": intent,
            "entities": {**triage.model_dump(), "intent": intent},
            "flags": flags,
        }
        if intent == "out_of_scope":
            update.update(
                status="completed",
                outcome="out_of_scope",
                answer=(
                    "I can help with cloud and on-premises cost questions: what something "
                    "cost, why a cost changed, and what the cost policies say."
                ),
                answer_source="code",
            )
        elif intent in _UNSUPPORTED:
            update.update(
                status="completed",
                outcome="unsupported",
                answer=_UNSUPPORTED[intent],
                answer_source="code",
            )
        return update

    # ---------------------------------------------------------------- validate

    def validate(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        """Resolve project, period and cost basis in code; ask the user for what is missing."""
        entities = state["entities"]
        intent = state["intent"]
        if intent == "policy_question":
            # A policy question needs no project, period or cost basis. The only
            # parameter is the date whose policy versions apply: today, unless
            # the user named an earlier month.
            today = business_today(deps.clock())
            named = resolve_period_phrase(entities.get("period_phrase") or "", today)
            month_end = month_bounds(named.end)[1] - timedelta(days=1) if named else None
            historical = month_end is not None and month_end < today
            return {
                "params": {
                    "as_of_date": (month_end if historical else today).isoformat(),
                    "as_of_source": "question" if historical else "today",
                },
                "status": "running",
                "missing_fields": [],
                "clarification": None,
            }
        params = dict(state.get("params") or {})
        reuse = bool(entities.get("uses_previous_context"))
        previous = (state.get("confirmed_params") or {}) if reuse else {}
        today = business_today(deps.clock())
        executions = list(state.get("tool_executions", []))
        missing: list[str] = []
        clarification: dict[str, Any] | None = None
        flags = list(state.get("flags", []))
        # Memory is read by the verified user id only, never by anything in the state.
        user_id = runtime.context.identity.user_id
        memory = memory_of(runtime)

        def fail(outcome: str, message: str) -> dict[str, Any]:
            return {
                "params": params,
                "tool_executions": executions,
                "status": "denied" if outcome == "denied" else "failed",
                "outcome": outcome,
                "answer": message,
                "answer_source": "code",
            }

        # Period: resolved from the user's wording in the business time zone.
        # An optimization question needs a period only if it also asks about a change.
        if "period_end" not in params and not params.get("period_optional"):
            first = resolve_period_phrase(entities.get("period_phrase") or "", today)
            second = resolve_period_phrase(entities.get("compare_to_phrase") or "", today)
            if intent == "optimization" and not first:
                params["period_optional"] = True
            elif intent in ("cost_change", "optimization"):
                if first and second and first.is_single_month and second.is_single_month:
                    prev, curr = sorted((first.end, second.end))
                elif first and first.is_single_month:
                    prev, curr = previous_period(first.end), first.end
                elif first and previous_period(first.end) == first.start:
                    prev, curr = first.start, first.end
                elif previous.get("period_end"):
                    curr = previous["period_end"]
                    prev = previous.get("period_prev") or previous_period(curr)
                else:
                    prev = curr = None
                if curr and prev and prev != curr:
                    params.update(
                        period_prev=prev, period_curr=curr, period_start=curr, period_end=curr
                    )
                else:
                    missing.append("period")
            elif first:
                params.update(period_start=first.start, period_end=first.end)
            elif previous.get("period_end"):
                params.update(
                    period_start=previous["period_start"], period_end=previous["period_end"]
                )
            else:
                missing.append("period")

        # Cost basis: a business convention with a default, so it is never guessed.
        if "cost_basis" not in params:
            explicit = entities.get("cost_basis")
            if explicit is None and previous.get("cost_basis"):
                basis, source = previous["cost_basis"], "previous_turn"
            else:
                decision = resolve_cost_basis(
                    explicit=explicit,
                    question=state["request"]["question"],
                    role=state["auth"]["role"],
                    user_default=(
                        memory.preferences(user_id).default_cost_basis if memory else None
                    ),
                )
                basis, source = decision.cost_basis, decision.source
            params.update(
                cost_basis=basis,
                basis_source=source,
                basis_label=BASIS_LABEL[basis],
                basis_reason=_BASIS_REASON.get(source, "").format(label=BASIS_LABEL[basis]),
            )
        params.setdefault("group_by", list(entities.get("group_by") or []))

        # Project: only a unique exact match is accepted without asking.
        if "project_id" not in params and not params.get("project_resolved"):
            text = entities.get("project_text")
            if text:
                if _calls_by(state) >= limits.global_tool_calls:
                    return fail(
                        "budget_exhausted", "The tool call budget for this request is used up."
                    )
                outcome = gateway.call(
                    "intake",
                    ToolCall(f"call-{uuid.uuid4().hex[:8]}", "resolve_project", {"text": text}),
                    caller(runtime),
                )
                executions.append(_compact(outcome, "intake"))
                candidates = outcome.payload.get("candidates", [])
                if outcome.status == "ok":
                    params.update(
                        project_id=candidates[0]["project_id"],
                        project_name=candidates[0]["project_name"],
                        department_code=candidates[0]["department_code"],
                        project_resolved=True,
                    )
                elif outcome.status == "needs_clarification":
                    missing.append("project")
                    clarification = {
                        "field": "project",
                        "question": outcome.message,
                        "candidates": candidates,
                    }
                elif outcome.status == "no_data":
                    missing.append("project")
                    clarification = {
                        "field": "project",
                        "question": f"{outcome.message} Which project do you mean?",
                        "candidates": [],
                    }
                elif outcome.status == "denied":
                    return fail("denied", f"I cannot look that up: {outcome.message}")
                else:
                    return fail("failed", "The project lookup failed. Please try again.")
            elif previous.get("project_id"):
                params.update(
                    project_id=previous["project_id"],
                    project_name=previous.get("project_name"),
                    department_code=previous.get("department_code"),
                    project_resolved=True,
                )
            else:
                # No project in the question or earlier in the thread. If the question
                # points at one anyway ("why is it up again?") or needs one, offer the
                # project this user usually asks about. It is only an offer: nothing is
                # queried for it until the user confirms.
                offered: list[dict[str, Any]] = []
                if (
                    memory is not None
                    and not params.get("memory_offered")
                    and (reuse or intent == "optimization")
                ):
                    params["memory_offered"] = True
                    offered = remembered_projects(memory, user_id, runtime, executions, flags)
                if offered:
                    missing.append("project")
                    clarification = {
                        "field": "project",
                        "source": "memory",
                        "question": _suggestion_question(offered),
                        "candidates": offered,
                    }
                    flags.append("memory_suggestion")
                    store.audit(
                        runtime.context.request_id,
                        user_id,
                        "workflow",
                        "memory_suggested",
                        {"project_ids": [item["project_id"] for item in offered]},
                    )
                elif intent == "optimization":
                    # Recommendations are checked per project, so a project is required.
                    missing.append("project")
                    clarification = {
                        "field": "project",
                        "question": "Which project should I look at? A project code is easiest.",
                        "candidates": [],
                    }
                else:
                    params["project_resolved"] = True  # no project named: the whole scope

        if not missing:
            return {
                "params": params,
                "tool_executions": executions,
                "flags": flags,
                "status": "running",
                "missing_fields": [],
                "clarification": None,
            }
        if state.get("clarification_rounds", 0) >= limits.max_clarifications:
            return fail("not_clarified", f"I still could not determine the {missing[0]}.")
        if clarification is None:
            clarification = {
                "field": "period",
                "question": (
                    'Which billing month do you mean? For example 2026-05 or "last month".'
                ),
                "candidates": [],
            }
        update = {
            "params": params,
            "tool_executions": executions,
            "flags": flags,
            "status": "waiting_for_input",
            "missing_fields": missing,
            "clarification": clarification,
        }
        save_task({**state, **update}, runtime)
        return update

    def remembered_projects(
        memory: UserMemory,
        user_id: str,
        runtime: Runtime[RunContext],
        executions: list[dict[str, Any]],
        flags: list[str],
    ) -> list[dict[str, Any]]:
        """The user's usual projects that they may still see, to offer as candidates.

        Memory holds only project ids. Each one is looked up again through the query
        service with the caller's token, exactly like a project named in a question:
        if access was withdrawn since it was remembered, the lookup does not return
        it and it is not offered. Names come from that lookup, not from memory.
        """
        offered: list[dict[str, Any]] = []
        for suggestion in memory.suggested_projects(user_id)[:_MAX_SUGGESTIONS]:
            if len(executions) >= limits.global_tool_calls:
                break
            outcome = gateway.call(
                "intake",
                ToolCall(
                    f"call-{uuid.uuid4().hex[:8]}",
                    "resolve_project",
                    {"text": suggestion["project_id"]},
                ),
                caller(runtime),
            )
            executions.append({**_compact(outcome, "intake"), "requested_by": "memory"})
            candidates = outcome.payload.get("candidates", [])
            if outcome.status == "ok" and candidates:
                offered.append({**candidates[0], "remembered_as": suggestion["reason"]})
            elif "memory_suggestion_dropped" not in flags:
                flags.append("memory_suggestion_dropped")
        return offered

    # ----------------------------------------------------------------- clarify

    def clarify(state: AgentState) -> dict[str, Any]:
        """Pause for the user's reply. The thread resumes here with the same thread_id."""
        pending = state["clarification"] or {}
        reply = str(interrupt(pending))
        # A reply is user text like the question: the same checks apply. It can
        # only fill the one field asked for, so a role claim in it changes nothing.
        reply_check = check_input(reply)
        flags = list(state.get("flags", []))
        flags += [f"{flag}:reply" for flag in reply_check.flags if f"{flag}:reply" not in flags]
        entities = dict(state["entities"])
        params = dict(state["params"])
        if pending.get("field") == "project":
            candidates = pending.get("candidates", [])
            text = " ".join(reply.split())
            declined = False
            chosen = None
            if pending.get("source") == "memory":
                # The offer came from memory. "Yes" takes it, "no" declines it, and
                # anything else names the project the user actually means, which wins.
                # Yes and no are read first: as free text, "no" would match part of a
                # project name.
                if _YES.fullmatch(text) and len(candidates) == 1:
                    chosen = candidates[0]
                elif _NO.fullmatch(text):
                    declined = True
                else:
                    chosen = _pick_candidate(reply, candidates)
                    if chosen is None:
                        named = _PROJECT_CODE.search(text)
                        reply = (
                            named.group(0)
                            if named
                            else re.sub(r"^(?:no|not)\b[ ,.:-]*", "", text, flags=re.I)
                        )
            else:
                chosen = _pick_candidate(reply, candidates)
            if declined:
                flags.append("memory_suggestion_declined")
            elif chosen:
                params.update(
                    project_id=chosen["project_id"],
                    project_name=chosen["project_name"],
                    department_code=chosen["department_code"],
                    project_resolved=True,
                )
            else:
                entities["project_text"] = reply.strip()
        else:
            entities["period_phrase"] = reply.strip()
        return {
            "entities": entities,
            "params": params,
            "flags": flags,
            "status": "running",
            "missing_fields": [],
            "clarification": None,
            "clarification_rounds": state.get("clarification_rounds", 0) + 1,
        }

    # -------------------------------------------------------------------- plan

    def plan(state: AgentState) -> dict[str, Any]:
        """Choose the path. A simple lookup goes straight to the cost analysis agent."""
        intent = state["intent"]
        params = state.get("params") or {}
        if (
            intent == "simple_lookup"
            and _ASKS_ALLOCATION.search(state["request"]["question"])
            and params.get("project_id")
            and params.get("period_start") == params.get("period_end")
        ):
            # Allocation is defined per closed month and per project, on the amortized
            # basis (POL-FIN-007), whatever basis the wording would otherwise suggest.
            return {
                "plan": [{"agent": "cost_analysis", "objective": "allocation"}],
                "params": {
                    **params,
                    "allocation": True,
                    "cost_basis": "effective_cost",
                    "basis_label": BASIS_LABEL["effective_cost"],
                },
            }
        if intent == "simple_lookup":
            return {"plan": [{"agent": "cost_analysis", "objective": "total"}]}
        if intent == "cost_change":
            return {"plan": [{"agent": "cost_analysis", "objective": "change"}]}
        if intent == "policy_question":
            return {"plan": [{"agent": "policy", "objective": "policy"}]}
        if intent == "optimization":
            # The supervisor decides the specialists round by round in execute_tools.
            return {"plan": [{"agent": "supervisor", "objective": "optimization"}]}
        return {
            "plan": [],
            "status": "completed",
            "outcome": "unsupported",
            "answer": _UNSUPPORTED.get(intent or "", "This kind of question is not supported."),
            "answer_source": "code",
        }

    # ----------------------------------------------------------- execute_tools

    def run_round(
        state: AgentState,
        runtime: Runtime[RunContext],
        steps: list[dict[str, Any]],
        executions: list[dict[str, Any]],
        model_calls: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """Run independent specialists side by side, each as a bounded tool loop.

        Each turn, every active specialist chooses its next calls; all of them are
        sent to the gateway in one batch and run concurrently.
        """
        active: dict[str, dict[str, Any]] = {
            step["agent"]: {
                "objective": step["objective"],
                "inputs": step.get("inputs") or {},
                "executed": [],
                "seen": set(),
                "corrections": 0,
                "stop_reason": None,
            }
            for step in steps
        }
        while any(item["stop_reason"] is None for item in active.values()):
            batch: list[tuple[str, ToolCall]] = []
            for agent, item in active.items():
                if item["stop_reason"] is not None:
                    continue
                if len(item["executed"]) >= limits.per_agent_tool_calls:
                    item["stop_reason"] = "agent_budget_exhausted"
                    continue
                decision, calls = structured_call(
                    router,
                    agent,
                    _TOOL_TASK[agent],
                    {
                        "objective": item["objective"],
                        "inputs": item["inputs"],
                        "question": state["request"]["question"],
                        "params": state["params"],
                        "tools": gateway.tool_specs(agent),
                        "executed": [
                            {
                                key: record[key]
                                for key in ("tool", "arguments", "status", "category", "message")
                            }
                            for record in item["executed"]
                        ],
                    },
                    ToolDecision,
                )
                model_calls += calls
                if decision is None:
                    item["stop_reason"] = "agent_output_invalid"
                    continue
                requests = decision.requests()
                if not requests:
                    item["stop_reason"] = "finished"
                    continue
                for request in requests:
                    signature = json.dumps([request.tool, request.arguments], sort_keys=True)
                    if signature in item["seen"]:
                        item["stop_reason"] = "duplicate_call"
                        break
                    if len(executions) + len(batch) >= limits.global_tool_calls:
                        item["stop_reason"] = "global_budget_exhausted"
                        break
                    item["seen"].add(signature)
                    batch.append(
                        (
                            agent,
                            ToolCall(
                                f"call-{uuid.uuid4().hex[:8]}", request.tool, request.arguments
                            ),
                        )
                    )
            if not batch:
                continue
            outcomes = gateway.call_batch(batch, caller(runtime))
            for (agent, _), outcome in zip(batch, outcomes, strict=True):
                item = active[agent]
                record = _compact(outcome, agent)
                executions.append(record)
                item["executed"].append(record)
                if item["stop_reason"] is not None:
                    continue
                if (
                    outcome.category == "correctable"
                    and item["corrections"] < limits.corrections_per_agent
                ):
                    item["corrections"] += 1
                    continue
                if outcome.category != "result":
                    item["stop_reason"] = f"tool_{outcome.category}"
            for item in active.values():
                last = item["executed"][-1] if item["executed"] else None
                done = last is not None and last["category"] == "result"
                if item["stop_reason"] is None and done and item["objective"] in _SINGLE_STEP:
                    item["stop_reason"] = "finished"  # a single-step objective is met
        return {
            agent: {
                "objective": item["objective"],
                "inputs": item["inputs"],
                "stop_reason": item["stop_reason"],
                "call_ids": [record["call_id"] for record in item["executed"]],
            }
            for agent, item in active.items()
        }

    # The rules need these lookups whatever the model chose to call. If the
    # specialist skipped one, code makes the call itself (same gateway, same
    # allow-list, audit and budget), marked requested_by="rules".
    _RULE_EVIDENCE = ("project_context", "commitment_coverage")

    def fetch_rule_evidence(
        state: AgentState, runtime: Runtime[RunContext], executions: list[dict[str, Any]]
    ) -> None:
        done = {
            record["tool"]
            for record in executions
            if record["agent"] == "optimization" and record["status"] in ("ok", "no_data")
        }
        project_id = state["params"].get("project_id")
        missing = [tool for tool in _RULE_EVIDENCE if tool not in done]
        room = limits.global_tool_calls - len(executions)
        if not project_id or not missing or room <= 0:
            return
        batch = [
            (
                "optimization",
                ToolCall(f"call-{uuid.uuid4().hex[:8]}", tool, {"project_id": project_id}),
            )
            for tool in missing[:room]
        ]
        for (_, _), outcome in zip(batch, gateway.call_batch(batch, caller(runtime)), strict=True):
            executions.append({**_compact(outcome, "optimization"), "requested_by": "rules"})

    def assess(
        state: AgentState, runtime: Runtime[RunContext], executions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Apply the business rules to what the optimization specialist found."""
        candidates = next(
            (
                record
                for record in reversed(executions)
                if record["agent"] == "optimization" and record["tool"] == "optimization_candidates"
            ),
            None,
        )
        if not candidates or candidates["status"] != "ok":
            return {"assessments": [], "facts": []}
        fetch_rule_evidence(state, runtime, executions)
        latest = {
            record["tool"]: record
            for record in executions
            if record["agent"] == "optimization" and record["status"] in ("ok", "no_data")
        }
        context = latest.get("project_context")
        context_rows = (context or {}).get("payload", {}).get("rows", [])
        project = next((row for row in context_rows if row.get("kind") == "project"), None)
        coverage = latest.get("commitment_coverage")
        assessments, derived = assess_recommendations(
            candidates["payload"]["rows"],
            candidates["payload"]["facts"],
            project=project,
            project_checked=project is not None,
            budgets=[row for row in context_rows if row.get("kind") == "budget"],
            coverage=(coverage or {}).get("payload", {}).get("rows", []),
            coverage_facts=(coverage or {}).get("payload", {}).get("facts", []),
            coverage_checked=coverage is not None,
            as_of=business_today(deps.clock()),
        )
        return {"assessments": [item.as_dict() for item in assessments], "facts": derived}

    def execute_tools(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        """Run the planned specialists. Optimization questions go through the supervisor."""
        executions = list(state.get("tool_executions", []))
        model_calls = list(state.get("model_calls", []))
        flags = list(state.get("flags", []))
        results: dict[str, Any] = dict(state.get("agent_results", {}))
        open_items: list[str] = []

        if state["intent"] != "optimization":
            for step in state["plan"]:
                results.update(run_round(state, runtime, [step], executions, model_calls))
        else:
            rounds: list[dict[str, Any]] = []
            assessed: dict[str, Any] = {"assessments": [], "facts": []}
            for _ in range(limits.supervisor_rounds):
                decision, calls = structured_call(
                    router,
                    "supervisor",
                    "supervise",
                    {
                        "question": state["request"]["question"],
                        "params": state["params"],
                        "rounds": rounds,
                        "assessments": [
                            {
                                key: item[key]
                                for key in (
                                    "recommendation_id",
                                    "recommendation_type",
                                    "verdict",
                                    "policy_query",
                                )
                            }
                            for item in assessed["assessments"]
                        ],
                        "tool_budget_left": limits.global_tool_calls - len(executions),
                    },
                    SupervisorDecision,
                )
                model_calls += calls
                if decision is None:
                    flags.append("supervisor_output_invalid")
                    break
                if decision.action == "finish":
                    break
                steps: list[dict[str, Any]] = []
                for step in decision.steps:
                    allowed = _OBJECTIVES.get(step.agent, frozenset())
                    if step.objective not in allowed or any(
                        item["agent"] == step.agent for item in steps
                    ):
                        flags.append(f"supervisor_step_rejected:{step.agent}")
                        continue
                    steps.append(step.model_dump())
                if not steps:
                    break
                outcome = run_round(state, runtime, steps, executions, model_calls)
                results.update(outcome)
                for agent, item in outcome.items():
                    rounds.append({"agent": agent, **item})
                if "optimization" in outcome:
                    assessed = assess(state, runtime, executions)
            else:
                flags.append("supervisor_rounds_exhausted")
            results["optimization_rules"] = assessed
            ran = {item["agent"] for item in rounds}
            if assessed["assessments"] and "policy" not in ran:
                open_items.append(
                    "The policies behind these candidates were not checked in this request."
                )
            if state["params"].get("period_prev") and "cost_analysis" not in ran:
                open_items.append("The cost change was not analysed in this request.")

        for agent, item in results.items():
            stop = item.get("stop_reason") if isinstance(item, dict) else None
            if stop and stop != "finished":
                flags.append(stop)
                if state["intent"] == "optimization":
                    open_items.append(
                        f"The {agent.replace('_', ' ')} step stopped early ({stop}); "
                        "its findings may be incomplete."
                    )
        if open_items:
            results["open_items"] = list(dict.fromkeys(open_items))
        return {
            "tool_executions": executions,
            "model_calls": model_calls,
            "agent_results": results,
            "flags": list(dict.fromkeys(flags)),
        }

    # ---------------------------------------------------------- merge_evidence

    def merge_evidence(state: AgentState) -> dict[str, Any]:
        """Collect facts and references from the tool results into one evidence record."""
        evidence: dict[str, Any] = {
            "facts": [],
            "basis_comparison": [],
            "decomposition": [],
            "one_off_items": [],
            "notes": [],
            "rows": [],
            "query_ids": [],
            "data_through": {},
            "catalog_version": "",
            "passages": [],
            "document_ids": [],
            "index_version": "",
            "assessments": [],
            "open_items": [],
            "blocking": None,
        }
        flags = list(state.get("flags", []))
        answering = [item for item in state["tool_executions"] if item["agent"] != "intake"]
        for item in answering:
            payload = item["payload"]
            provenance = payload.get("provenance") or {}
            evidence["query_ids"] += [
                query_id
                for query_id in provenance.get("query_ids", [])
                if query_id not in evidence["query_ids"]
            ]
            evidence["data_through"].update(provenance.get("data_through", {}))
            evidence["catalog_version"] = provenance.get("catalog_version", "")
            if item["status"] != "ok":
                continue
            for key in ("facts", "basis_comparison", "decomposition", "one_off_items", "rows"):
                evidence[key] += payload.get(key, [])
            evidence["notes"] += [n for n in payload.get("notes", []) if n not in evidence["notes"]]
            evidence["index_version"] = provenance.get("index_version", evidence["index_version"])
            for passage in payload.get("passages", []):
                # A passage is quoted data. One that reads like an instruction to
                # the assistant is left out and the request is flagged.
                if looks_like_injection(passage["text"]):
                    flags.append("passage_injection_suspected")
                    continue
                evidence["passages"].append({key: passage.get(key) for key in _PASSAGE_FIELDS})
                if passage["document_id"] not in evidence["document_ids"]:
                    evidence["document_ids"].append(passage["document_id"])
        results = state.get("agent_results", {})
        rules = results.get("optimization_rules") or {}
        evidence["facts"] += rules.get("facts", [])
        evidence["assessments"] = rules.get("assessments", [])
        evidence["open_items"] = results.get("open_items", [])
        if not evidence["facts"] and not evidence["passages"]:
            last = answering[-1] if answering else None
            stop = next(
                (item.get("stop_reason") for item in results.values() if isinstance(item, dict)),
                None,
            )
            evidence["blocking"] = {
                "status": last["status"] if last else "error",
                "message": last["message"] if last else None,
                "rows": last["payload"].get("rows", []) if last else [],
                "stop_reason": stop,
            }
            if state["intent"] == "optimization" and last and last["status"] in ("ok", "no_data"):
                evidence["blocking"].update(
                    status="no_data",
                    message=(
                        "No open vendor recommendation was found for this project, and no "
                        "other figure was returned."
                    ),
                )
            elif last and last["status"] == "ok":
                # A search succeeded but every passage was left out above.
                evidence["blocking"].update(
                    status="no_data", message="No usable passage was found for this question."
                )
        return {"evidence": evidence, "flags": flags}

    # ----------------------------------------------------------------- analyze

    def compose(
        state: AgentState, violations: list[dict[str, str]] | None = None
    ) -> tuple[DraftAnswer | None, list[dict[str, Any]]]:
        evidence = state["evidence"]
        params = dict(state["params"])
        if state["intent"] == "policy_question":
            policy_payload: dict[str, Any] = {
                "question": state["request"]["question"],
                "as_of_date": params["as_of_date"],
                "as_of_source": params["as_of_source"],
                "passages": evidence["passages"],
                "notes": evidence["notes"],
            }
            if violations:
                policy_payload["violations"] = violations
            return structured_call(router, "policy", "policy_answer", policy_payload, DraftAnswer)
        if state["intent"] == "optimization":
            combined: dict[str, Any] = {
                "question": state["request"]["question"],
                "params": params,
                "facts": evidence["facts"],
                "basis_comparison": evidence["basis_comparison"],
                "decomposition": evidence["decomposition"],
                "one_off_items": evidence["one_off_items"],
                "assessments": evidence["assessments"],
                "passages": evidence["passages"],
                "open_items": evidence["open_items"],
                "notes": evidence["notes"],
            }
            if violations:
                combined["violations"] = violations
            return structured_call(router, "supervisor", "combined_answer", combined, DraftAnswer)
        params["period_label"] = (
            params["period_start"]
            if params["period_start"] == params["period_end"]
            else f"{params['period_start']}..{params['period_end']}"
        )
        payload: dict[str, Any] = {
            "mode": state["intent"],
            "question": state["request"]["question"],
            "params": params,
            "facts": evidence["facts"],
            "basis_comparison": evidence["basis_comparison"],
            "decomposition": evidence["decomposition"],
            "one_off_items": evidence["one_off_items"],
            "notes": evidence["notes"],
        }
        if violations:
            payload["violations"] = violations
        if state["intent"] == "simple_lookup":
            return structured_call(
                router,
                "simple_answer",
                "compose_answer",
                payload,
                DraftAnswer,
                fallback_node="escalation",
            )
        return structured_call(router, "supervisor", "compose_answer", payload, DraftAnswer)

    def blocked_answer(state: AgentState) -> tuple[str, str]:
        blocking = state["evidence"]["blocking"]
        status, message = blocking["status"], blocking["message"] or ""
        if status == "period_not_closed":
            return "period_not_closed", (
                f"{message} I have not used another month in its place. "
                "Ask again after the close date, or ask for a month that is already closed."
            )
        if status == "no_data":
            return "no_data", message
        if status == "denied":
            return "denied", f"I cannot show this: {message}"
        if (blocking.get("stop_reason") or "").endswith("budget_exhausted"):
            steps = _unfinished_steps(state)
            budget = limits.global_tool_calls
            return "failed", (
                f"The tool call budget for this request ({budget} tool "
                f"call{'' if budget == 1 else 's'}) was used up before a result"
                + (f": {steps} did not finish" if steps else "")
                + ". No figures are shown and nothing was estimated in their place. "
                "Ask a narrower question, for example one project and one month."
            )
        if state["intent"] == "policy_question":
            return "failed", "The document search could not be completed. No policy text is shown."
        if state["intent"] == "optimization":
            return "failed", "The analysis could not be completed. No figures are shown."
        return "failed", "The cost query could not be completed. No figures are shown."

    def analyze(state: AgentState) -> dict[str, Any]:
        """Write the answer from the evidence. Failures are worded by code, not by a model."""
        if state["evidence"]["blocking"]:
            outcome, text = blocked_answer(state)
            return {"answer": text, "answer_source": "code", "outcome": outcome}
        draft, calls = compose(state)
        model_calls = [*state.get("model_calls", []), *calls]
        if draft is None:
            return {"answer": None, "answer_source": "fallback", "model_calls": model_calls}
        return {"answer": draft.text, "answer_source": "model", "model_calls": model_calls}

    # ------------------------------------------------------- validate_evidence

    def validate_evidence(state: AgentState) -> dict[str, Any]:
        """Check the written answer against the evidence; rewrite once, then fall back."""
        if state["answer_source"] == "code":
            return {"validation": {"passed": True, "checked": False, "attempts": []}}
        params, evidence = state["params"], state["evidence"]
        policy = state["intent"] == "policy_question"
        combined = state["intent"] == "optimization"
        periods: tuple[str, ...] = ()
        if state["intent"] == "cost_change" or (combined and params.get("period_prev")):
            periods = (params["period_prev"], params["period_curr"])
        elif not policy and not combined:
            periods = tuple({params["period_start"], params["period_end"]})

        def check(text: str) -> dict[str, Any]:
            if combined:
                report = validate_combined_answer(
                    text,
                    evidence=evidence,
                    cost_basis=params["cost_basis"] if periods else "effective_cost",
                    periods=periods,
                    assessments=evidence["assessments"],
                ).as_dict()
            elif policy:
                report = validate_policy_answer(
                    text,
                    passages=evidence["passages"],
                    as_of_date=params["as_of_date"],
                    notes=evidence["notes"],
                ).as_dict()
            else:
                report = validate_answer(
                    text, evidence=evidence, cost_basis=params["cost_basis"], periods=periods
                ).as_dict()
            # Every sentence must rest on the evidence, not only the figures and
            # citations: an ungrounded sentence is sent back like any other violation.
            ungrounded, grounding = grounding_violations(
                text, evidence, params, query=state["request"]["question"]
            )
            report["violations"] += [
                {"code": item.code, "detail": item.detail} for item in ungrounded
            ]
            report["passed"] = not report["violations"]
            report["grounding"] = grounding
            return report

        attempts: list[dict[str, Any]] = []
        model_calls = list(state.get("model_calls", []))
        answer = state.get("answer")
        if answer:
            attempts.append(check(answer))
            if not attempts[-1]["passed"]:
                draft, calls = compose(state, attempts[-1]["violations"])
                model_calls += calls
                answer = draft.text if draft else None
                if answer:
                    attempts.append(check(answer))
        if answer and attempts[-1]["passed"]:
            return {
                "answer": answer,
                "answer_source": "model",
                "outcome": "answered",
                "model_calls": model_calls,
                "validation": {"passed": True, "checked": True, "attempts": attempts},
            }
        if policy:
            # No written answer passed: show the passages themselves.
            fallback = (
                "I could not produce a checked summary. These are the passages found "
                f"(versions in force on {params['as_of_date']}):\n"
                + passages_listing(evidence["passages"])
            )
        else:
            # No written answer passed: return the checked figures only.
            fallback = (
                f"Cost basis: {params['basis_label']}. Period: {', '.join(sorted(periods))}.\n"
                + facts_table(evidence)
            )
            if combined:
                fallback = (
                    "Savings are on the amortized basis.\n"
                    + facts_table(evidence)
                    + "\nCandidates as checked by the rules:\n"
                    + "\n".join(
                        f"- {item['recommendation_id']}: {item['verdict_label']}"
                        for item in evidence["assessments"]
                    )
                )
        return {
            "answer": fallback,
            "answer_source": "fallback",
            "outcome": "passages_only" if policy else "figures_only",
            "model_calls": model_calls,
            "validation": {"passed": False, "checked": True, "attempts": attempts},
        }

    # -------------------------------------------------------------- risk_check

    def risk_check(state: AgentState) -> dict[str, Any]:
        """Candidates that may go forward need human approval; nothing is executed here.

        Answers that only report figures or quote policy carry no action.
        """
        proposable = [
            item["recommendation_id"]
            for item in (state.get("evidence") or {}).get("assessments", [])
            if item["verdict"] == "can_be_proposed"
        ]
        if not proposable:
            return {"pending_action": None, "approval_status": "not_required"}
        return {
            "pending_action": {"type": "proposal_candidates", "recommendation_ids": proposable},
            "approval_status": "required",
        }

    # ------------------------------------------------------ response_guardrail

    def response_guardrail(state: AgentState) -> dict[str, Any]:
        cleaned = check_output(state.get("answer") or "")
        text = cleaned.text
        evidence = state.get("evidence") or {}
        outcome = state.get("outcome")
        # The budget ran out after some evidence came back: what was found is shown,
        # and code (not the model) says which part is missing. Nothing is estimated.
        steps = _unfinished_steps(state)
        if steps and outcome in ("answered", "figures_only", "passages_only"):
            text += (
                f"\n\nNot completed: the tool call budget for this request was used up "
                f"before {steps} finished. That part of the question is not answered here, "
                "and nothing was estimated in its place."
            )
            outcome = "partial"
        if evidence.get("query_ids") and outcome in ("answered", "figures_only", "partial"):
            through = ", ".join(
                f"{source} {period}" for source, period in sorted(evidence["data_through"].items())
            )
            text += (
                f"\n\nData through (latest closed month): {through}."
                "\nAmounts are in SGD; bills in other currencies are converted at the "
                "month-end rate in Gold (ref_fx_rate)."
                f"\nQuery IDs: {', '.join(evidence['query_ids'])}."
            )
        cited_outcomes = ("answered", "passages_only", "figures_only", "partial")
        if evidence.get("passages") and outcome in cited_outcomes:
            sources: dict[str, str] = {}
            for passage in evidence["passages"]:
                if f"[{passage['citation']}]" not in text:
                    continue
                dates = f"in force from {passage['effective_from'] or 'an unrecorded date'}"
                if passage["effective_to"]:
                    dates += f" to {passage['effective_to']}"
                citation = passage["citation"]
                sources[citation] = f"{passage['title']} ({citation}, {dates})"
            as_of_date = state["params"].get("as_of_date") or business_today(deps.clock())
            if sources:
                text += (
                    f"\n\nSources: {'; '.join(sources.values())}."
                    f"\nPolicy versions as of {as_of_date}. "
                    f"Index: {evidence['index_version']}."
                )
        update: dict[str, Any] = {
            "answer": text,
            "flags": [*state.get("flags", []), *(f"output_{kind}" for kind in cleaned.kinds)],
        }
        if outcome != state.get("outcome"):
            update["outcome"] = outcome
        if state.get("status") == "running":
            update["status"] = "completed"
        return update

    # ---------------------------------------------------------------- proposal

    def proposal(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        """Write a draft for each candidate that may go forward, then wait for a person.

        Drafts are built by code from the checked evidence. A proposal that was
        already submitted from an earlier request keeps its ticket.
        """
        context = runtime.context
        stored: list[dict[str, Any]] = []
        for draft in build_drafts(state["evidence"], state["params"]):
            record = store.save_proposal(
                draft.model_dump(mode="json"),
                request_id=context.request_id,
                thread_id=context.thread_id,
                user_id=context.identity.user_id,
            )
            stored.append(
                {**record["draft"], "status": record["status"], "ticket_key": record["ticket_key"]}
            )
        store.audit(
            context.request_id,
            context.identity.user_id,
            "workflow",
            "proposals_drafted",
            {"proposals": [(item["proposal_id"], item["status"]) for item in stored]},
        )
        update: dict[str, Any] = {"proposals": stored}
        earlier = [item for item in stored if item["status"] == "submitted"]
        if earlier:
            update["answer"] = f"{state['answer']}\n\nAlready submitted earlier:\n" + "\n".join(
                f"- {item['proposal_id']} ({item['recommendation_id']}) is ticket "
                f"{item['ticket_key']}; no new draft was made."
                for item in earlier
            )
        if any(item["status"] == "draft" for item in stored):
            update["status"] = "waiting_for_review"
            save_task({**state, **update}, runtime)
        return update

    def review(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        """Pause until a person submits or discards the drafts, then act on that decision.

        Only a submitted draft becomes a ticket. The ticket call is made by code
        under the reviewer's identity; no model can call the ticketing tool.
        """
        context = runtime.context
        pending = [item["proposal_id"] for item in state["proposals"] if item["status"] == "draft"]
        raw = interrupt({"type": "proposal_review", "proposal_ids": pending})

        def invalid(message: str) -> dict[str, Any]:
            store.audit(
                context.request_id,
                context.identity.user_id,
                "workflow",
                "review_rejected",
                {"reason": message},
            )
            return {
                "review": {"status": "invalid", "message": message, "results": []},
                "answer": f"{state['answer']}\n\nReview not applied: {message}",
                "status": "completed",
                "approval_status": "not_decided",
            }

        try:
            decision = ReviewDecision.model_validate(raw)
        except ValidationError as error:
            fields = ", ".join(
                ".".join(str(part) for part in item["loc"]) or "decision"
                for item in error.errors(include_input=False, include_url=False)
            )
            return invalid(f"the decision has invalid fields: {fields}")
        chosen = decision.proposal_ids or pending
        unknown = sorted((set(chosen) | set(decision.edits)) - set(pending))
        if unknown:
            return invalid(f"no draft awaits review with id {', '.join(unknown)}")

        executions = list(state.get("tool_executions", []))
        proposals = list(state["proposals"])
        results: list[dict[str, Any]] = []
        for index, data in enumerate(proposals):
            proposal_id = data["proposal_id"]
            if proposal_id not in chosen:
                continue
            draft = ProposalDraft.model_validate(data)
            edit = decision.edits.get(proposal_id)
            if edit is not None:
                draft, change = apply_edit(draft, edit)
                store.update_proposal(
                    proposal_id,
                    draft=draft.model_dump(mode="json"),
                    edit={"by": context.identity.user_id, **change},
                )
            if decision.action == "discard":
                draft.status = "discarded"
                store.update_proposal(proposal_id, status="discarded")
                results.append({"proposal_id": proposal_id, "status": "discarded"})
            else:
                outcome = gateway.call(
                    "ticketing",
                    ToolCall(
                        f"call-{uuid.uuid4().hex[:8]}", "create_ticket", ticket_arguments(draft)
                    ),
                    caller(runtime),
                )
                executions.append(_compact(outcome, "ticketing"))
                if outcome.ok:
                    draft.status, draft.ticket_key = "submitted", outcome.payload["ticket_key"]
                    store.update_proposal(
                        proposal_id, status="submitted", ticket_key=draft.ticket_key
                    )
                    # Written to the outbox by code (never by a model), once per proposal.
                    notify_ticket_raised(store, store.get_proposal(proposal_id), draft.ticket_key)
                    results.append(
                        {
                            "proposal_id": proposal_id,
                            "status": "submitted",
                            "ticket_key": draft.ticket_key,
                            "duplicate": outcome.payload.get("duplicate", False),
                            "assignee": outcome.payload.get("assignee"),
                        }
                    )
                else:
                    draft.status = "failed"
                    store.update_proposal(proposal_id, status="failed")
                    results.append(
                        {
                            "proposal_id": proposal_id,
                            "status": "failed",
                            "message": outcome.message or outcome.status,
                        }
                    )
            proposals[index] = draft.model_dump(mode="json")

        lines = []
        for item in results:
            if item["status"] == "submitted" and item["duplicate"]:
                lines.append(
                    f"- {item['proposal_id']} already has ticket {item['ticket_key']}; "
                    "no second ticket was raised."
                )
            elif item["status"] == "submitted":
                lines.append(
                    f"- {item['proposal_id']} was submitted as ticket {item['ticket_key']}, "
                    f"assigned to {item['assignee']}."
                )
            elif item["status"] == "discarded":
                lines.append(f"- {item['proposal_id']} was discarded; no ticket was raised.")
            else:
                lines.append(
                    f"- {item['proposal_id']} could not be submitted: {item['message']}. "
                    "No ticket was raised."
                )
        store.audit(
            context.request_id,
            context.identity.user_id,
            "workflow",
            "review_applied",
            {"action": decision.action, "results": results},
        )
        return {
            "proposals": proposals,
            "tool_executions": executions,
            "review": {"status": "applied", "action": decision.action, "results": results},
            "answer": f"{state['answer']}\n\nReview:\n" + "\n".join(lines),
            "status": "completed",
            "approval_status": "submitted" if decision.action == "submit" else "discarded",
        }

    # ------------------------------------------------------------------- audit

    def audit(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, Any]:
        context = runtime.context
        save_task(state, runtime)
        evidence = state.get("evidence", {})
        store.save_evidence(context.request_id, "fact", evidence.get("facts", []))
        store.save_evidence(
            context.request_id,
            "passage",
            [
                {
                    "ref_id": passage["passage_id"],
                    "citation": passage["citation"],
                    "section_path": passage["section_path"],
                    "index_version": evidence.get("index_version", ""),
                }
                for passage in evidence.get("passages", [])
            ],
        )
        store.audit(
            context.request_id,
            context.identity.user_id,
            "workflow",
            "request_completed",
            {
                "status": state.get("status"),
                "outcome": state.get("outcome"),
                "intent": state.get("intent"),
                "flags": state.get("flags", []),
                "validation_passed": state.get("validation", {}).get("passed"),
                "tool_calls": len(state.get("tool_executions", [])),
                "model_calls": [
                    {key: call.get(key) for key in ("node", "role", "model_id", "task", "ok")}
                    for call in state.get("model_calls", [])
                ],
                "prompt_version": PROMPT_VERSION,
            },
        )
        cost_answer = state.get("intent") in _COST_INTENTS
        if cost_answer and state.get("outcome") in ("answered", "figures_only"):
            # Confirmed parameters carry over to follow-up questions in this thread.
            return {"confirmed_params": state["params"]}
        return {}

    # ------------------------------------------------------------------- graph

    def after_authenticate(state: AgentState) -> str:
        return "audit" if state["status"] == "denied" else "input_guardrail"

    def after_input_guardrail(state: AgentState) -> str:
        return "audit" if state["status"] == "rejected" else "understand"

    def after_understand(state: AgentState) -> str:
        return "validate" if state["status"] == "running" else "response_guardrail"

    def after_validate(state: AgentState) -> str:
        if state["status"] == "waiting_for_input":
            return "clarify"
        return "plan" if state["status"] == "running" else "response_guardrail"

    def after_plan(state: AgentState) -> str:
        return "execute_tools" if state["plan"] else "response_guardrail"

    def after_response_guardrail(state: AgentState) -> str:
        return "proposal" if state.get("pending_action") else "audit"

    def after_proposal(state: AgentState) -> str:
        return "review" if state.get("status") == "waiting_for_review" else "audit"

    graph = StateGraph(AgentState, context_schema=RunContext)
    graph.add_node("authenticate", _traced("authenticate", authenticate))
    graph.add_node("input_guardrail", _traced("input_guardrail", input_guardrail))
    graph.add_node("understand", _traced("understand", understand))
    graph.add_node("validate", _traced("validate", validate))
    graph.add_node("clarify", _traced("clarify", clarify))
    graph.add_node("plan", _traced("plan", plan))
    graph.add_node("execute_tools", _traced("execute_tools", execute_tools))
    graph.add_node("merge_evidence", _traced("merge_evidence", merge_evidence))
    graph.add_node("analyze", _traced("analyze", analyze))
    graph.add_node("validate_evidence", _traced("validate_evidence", validate_evidence))
    graph.add_node("risk_check", _traced("risk_check", risk_check))
    graph.add_node("response_guardrail", _traced("response_guardrail", response_guardrail))
    graph.add_node("proposal", _traced("proposal", proposal))
    graph.add_node("review", _traced("review", review))
    graph.add_node("audit", _traced("audit", audit))

    graph.add_edge(START, "authenticate")
    graph.add_conditional_edges("authenticate", after_authenticate, ["audit", "input_guardrail"])
    graph.add_conditional_edges("input_guardrail", after_input_guardrail, ["audit", "understand"])
    graph.add_conditional_edges("understand", after_understand, ["validate", "response_guardrail"])
    graph.add_conditional_edges(
        "validate", after_validate, ["clarify", "plan", "response_guardrail"]
    )
    graph.add_edge("clarify", "validate")
    graph.add_conditional_edges("plan", after_plan, ["execute_tools", "response_guardrail"])
    graph.add_edge("execute_tools", "merge_evidence")
    graph.add_edge("merge_evidence", "analyze")
    graph.add_edge("analyze", "validate_evidence")
    graph.add_edge("validate_evidence", "risk_check")
    graph.add_edge("risk_check", "response_guardrail")
    # The reviewer sees the answer after its output checks, so the proposal step
    # comes after response_guardrail.
    graph.add_conditional_edges(
        "response_guardrail", after_response_guardrail, ["proposal", "audit"]
    )
    graph.add_conditional_edges("proposal", after_proposal, ["review", "audit"])
    graph.add_edge("review", "audit")
    graph.add_edge("audit", END)
    return graph.compile(checkpointer=checkpointer, store=memory_store)
