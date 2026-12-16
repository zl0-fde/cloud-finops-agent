"""The model boundary.

Every model call goes through ``structured_call``: the model returns text, the
code parses it as JSON and validates it against a schema. Nothing a model says
is used before it passes that check.

Graph nodes ask for a model by node name. ``ModelRouter`` maps each node to a
model role, so changing which model serves a node is a config change.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Protocol, TypeVar

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from finops_agent.contracts.query import CostBasis
from finops_agent.observability.metrics import record_model_call
from finops_agent.observability.tracing import set_attributes, start_span

T = TypeVar("T", bound=BaseModel)

Intent = Literal["simple_lookup", "cost_change", "optimization", "policy_question", "out_of_scope"]


class Triage(BaseModel):
    """What the user asked for, as extracted by the triage model."""

    model_config = ConfigDict(extra="forbid")

    intent: Intent
    project_text: str | None = Field(default=None, max_length=200)
    period_phrase: str | None = Field(default=None, max_length=60)
    compare_to_phrase: str | None = Field(default=None, max_length=60)
    cost_basis: CostBasis | None = Field(
        default=None, description="Only when the user named a basis; never a guess"
    )
    group_by: list[str] = Field(default_factory=list, max_length=3)
    uses_previous_context: bool = False
    confident: bool = True


REASON_MAX = 300


def _clip_reason(value: Any) -> Any:
    # "reason" is only logged and traced; nothing is decided from it. A model that
    # explains at length (seen with Claude Sonnet 4.6) should not void the whole
    # decision, so it is cut to size instead of rejected. Every other field is
    # still checked strictly.
    if isinstance(value, str) and len(value) > REASON_MAX:
        return value[: REASON_MAX - 1] + "…"
    return value


Reason = Annotated[str, BeforeValidator(_clip_reason), Field(max_length=REASON_MAX)]


class ToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolDecision(BaseModel):
    """A specialist's next step: call one tool, call several independent tools, or stop."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["call", "finish"]
    tool: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    calls: list[ToolRequest] = Field(
        default_factory=list,
        max_length=4,
        description="Independent calls to run side by side instead of tool/arguments",
    )
    reason: Reason = ""

    def requests(self) -> list[ToolRequest]:
        if self.action != "call":
            return []
        if self.calls:
            return list(self.calls)
        return [ToolRequest(tool=self.tool, arguments=self.arguments)] if self.tool else []


class SupervisorStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str
    objective: str
    inputs: dict[str, Any] = Field(default_factory=dict)


class SupervisorDecision(BaseModel):
    """Which specialists run next. Steps in one decision must not depend on each other."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["dispatch", "finish"]
    steps: list[SupervisorStep] = Field(default_factory=list, max_length=3)
    reason: Reason = ""


class DraftAnswer(BaseModel):
    """An answer and the facts and document passages it relies on."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=6000)
    fact_ids: list[str] = Field(default_factory=list, max_length=60)
    passage_ids: list[str] = Field(default_factory=list, max_length=20)


@dataclass(frozen=True)
class ModelReply:
    text: str
    model_id: str
    input_tokens: int = 0
    output_tokens: int = 0


class Reasoner(Protocol):
    model_id: str

    def complete(self, task: str, payload: dict[str, Any]) -> ModelReply: ...


# Which model role serves which graph node. Triage and the wording of simple
# lookups are format-bound and checkable, so the small model does them.
DEFAULT_ASSIGNMENT: dict[str, str] = {
    "triage": "haiku",
    "simple_answer": "haiku",
    "escalation": "sonnet",
    "cost_analysis": "sonnet",
    "optimization": "sonnet",
    "policy": "sonnet",
    "supervisor": "sonnet",
    # The daily summary of a user's past questions (finops_agent.memory.summarise).
    "memory_summary": "haiku",
}


@dataclass
class ModelRouter:
    models: dict[str, Reasoner]
    assignment: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ASSIGNMENT))

    def role_for(self, node: str) -> str:
        return self.assignment[node]

    def for_node(self, node: str) -> Reasoner:
        return self.models[self.assignment[node]]

    def model_ids(self) -> dict[str, str]:
        return {role: model.model_id for role, model in sorted(self.models.items())}


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")
_FENCED_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def parse_json_object(text: str) -> dict[str, Any]:
    """Read the one JSON object in a model reply.

    The prompts ask for the object and nothing else. Newer models sometimes add a
    sentence before it, or put it in a fenced block after a sentence (seen with
    Claude Sonnet 4.6 on Bedrock). That is accepted only when the reply holds
    exactly one JSON object; two objects are ambiguous and rejected. The result
    is still validated against the task's schema by the caller.
    """
    cleaned = _FENCE.sub("", text.strip())
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        value = _single_embedded_object(text)
    if not isinstance(value, dict):
        raise ValueError("Model output is not a JSON object")
    return value


def _single_embedded_object(text: str) -> Any:
    blocks = _FENCED_BLOCK.findall(text)
    if len(blocks) == 1:
        return json.loads(blocks[0])
    if len(blocks) > 1:
        raise ValueError("Model output has more than one JSON block")
    decoder = json.JSONDecoder()
    start = text.find("{")
    if start < 0:
        raise ValueError("Model output has no JSON object")
    value, end = decoder.raw_decode(text, start)
    if "{" in text[end:]:
        raise ValueError("Model output has more than one JSON object")
    return value


def structured_call(
    router: ModelRouter,
    node: str,
    task: str,
    payload: dict[str, Any],
    schema: type[T],
    *,
    fallback_node: str | None = None,
) -> tuple[T | None, list[dict[str, Any]]]:
    """Call the node's model and validate its output.

    If the output fails the schema and ``fallback_node`` is given, the same
    task is handed to that node's model once. Without a fallback, a reply that
    cannot be read as one JSON object (``parse_json_object`` refuses it) is asked
    for again once, with the reason in ``output_error``; a reply that is readable
    but breaks the schema is not retried. Returns the parsed value (or ``None``)
    and one record per model call for tracing.
    """
    records: list[dict[str, Any]] = []
    attempts: list[tuple[str, dict[str, Any]]] = [(node, payload)]
    if fallback_node is not None:
        attempts.append((fallback_node, payload))
    index = 0
    while index < len(attempts):
        candidate, call_payload = attempts[index]
        index += 1
        unreadable: str | None = None
        model = router.for_node(candidate)
        started = time.perf_counter()
        record: dict[str, Any] = {
            "node": candidate,
            "role": router.role_for(candidate),
            "model_id": model.model_id,
            "task": task,
        }
        with start_span(
            "model.call",
            {
                "graph.node": candidate,
                "model.role": record["role"],
                "model.id": model.model_id,
                "model.task": task,
                "openinference.span.kind": "LLM",
                "llm.model_name": model.model_id,
            },
        ) as span:
            try:
                reply = model.complete(task, call_payload)
                record["input_tokens"] = reply.input_tokens
                record["output_tokens"] = reply.output_tokens
                try:
                    value = parse_json_object(reply.text)
                except ValueError as exc:
                    unreadable = str(exc)
                    raise
                parsed = schema.model_validate(value)
            except (ValidationError, ValueError) as exc:
                record["ok"] = False
                record["error"] = type(exc).__name__
                parsed = None
            else:
                record["ok"] = True
            if "output_error" in call_payload:
                record["repair"] = True
            record["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
            set_attributes(
                span,
                {
                    "model.ok": record["ok"],
                    "model.error": record.get("error"),
                    "model.input_tokens": record.get("input_tokens", 0),
                    "model.output_tokens": record.get("output_tokens", 0),
                    "llm.token_count.prompt": record.get("input_tokens", 0),
                    "llm.token_count.completion": record.get("output_tokens", 0),
                    "elapsed_ms": record["elapsed_ms"],
                },
            )
        records.append(record)
        record_model_call(record)
        if parsed is not None:
            return parsed, records
        if unreadable and fallback_node is None and "output_error" not in call_payload:
            # One repair: say why the reply could not be read (e.g. two JSON objects after
            # the model changed its mind mid-reply) and ask for it again. Never guessed.
            attempts.append((candidate, {**call_payload, "output_error": unreadable}))
    return None, records
