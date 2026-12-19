"""The single entry point agents use to call tools.

Locally this plays the part of the managed tool gateway: it connects to the MCP
servers, enforces which agent role may call which tool, attaches the caller's
identity to each call, classifies failures, retries the retryable ones and
writes an audit record for every call.

The graph is synchronous; MCP clients are asynchronous. The gateway owns one
background event loop that holds the MCP sessions, and exposes blocking methods.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from finops_agent.observability.metrics import metrics
from finops_agent.observability.tracing import (
    capture_context,
    mark_error,
    set_attributes,
    start_span,
)
from finops_agent.persistence.store import Store
from finops_agent.tools.context import AUTHORIZATION_META, REQUEST_ID_META

Category = Literal["result", "correctable", "retryable", "stop"]

# Which agent role may call which tool. A tool that is not listed for a role
# cannot be called by it, whatever the model asks for.
DEFAULT_ALLOWLIST: dict[str, frozenset[str]] = {
    "intake": frozenset({"resolve_project", "data_availability"}),
    "cost_analysis": frozenset(
        {"query_cost", "compare_periods", "data_availability", "explain_allocation"}
    ),
    "policy": frozenset({"search_documents"}),
    "optimization": frozenset(
        {"optimization_candidates", "project_context", "commitment_coverage"}
    ),
    # Used by code after a person submits a proposal; no model is given this role.
    "ticketing": frozenset({"create_ticket", "get_ticket_status"}),
}

# Tools with side effects. A timeout does not prove they did not run, so they
# are never retried blindly.
WRITE_TOOLS: frozenset[str] = frozenset({"create_ticket"})

# A write tool with a read-only status lookup keyed by its action id. After a
# retryable failure the gateway asks the lookup first: if the write went through,
# that result is returned; only if it did not is the write sent again, with the
# same action id. Write tools without a lookup are never retried.
WRITE_STATUS_LOOKUP: dict[str, tuple[str, str]] = {
    "create_ticket": ("get_ticket_status", "proposal_id"),
}

_RESULT_STATUSES = {"ok", "no_data", "period_not_closed", "needs_clarification"}
_RETRYABLE_CODES = {"timeout", "throttled", "unavailable"}


@dataclass(frozen=True)
class InMemoryEndpoint:
    """An MCP server object in this process, reached over in-memory streams."""

    server: FastMCP


@dataclass(frozen=True)
class StdioEndpoint:
    """An MCP server started as a child process and reached over stdio."""

    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] | None = None


Endpoint = InMemoryEndpoint | StdioEndpoint


@dataclass(frozen=True)
class Caller:
    """Who a tool call is made for. Built from the verified request, not by the model."""

    access_token: str
    user_id: str
    request_id: str


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolOutcome:
    call_id: str
    tool: str
    arguments: dict[str, Any]
    status: str
    category: Category
    payload: dict[str, Any]
    message: str | None
    attempts: int
    elapsed_ms: int

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class GatewayNotStarted(RuntimeError):
    pass


def classify(payload: dict[str, Any]) -> Category:
    """How the agent loop should react to a tool result."""
    status = payload.get("status")
    if status in _RESULT_STATUSES:
        return "result"
    if status == "invalid_request":
        return "correctable"  # the agent may fix its arguments once
    if status == "error" and payload.get("error_code") in _RETRYABLE_CODES:
        return "retryable"
    return "stop"  # denied, unsupported, engine errors: do not try again


class ToolGateway:
    def __init__(
        self,
        endpoints: Mapping[str, Endpoint],
        *,
        store: Store,
        allowlist: Mapping[str, frozenset[str]] | None = None,
        max_retries: int = 2,
        backoff_seconds: float = 0.2,
        call_timeout_seconds: float = 40.0,
    ) -> None:
        self._endpoints = dict(endpoints)
        self._store = store
        self._allowlist = dict(allowlist or DEFAULT_ALLOWLIST)
        self._max_retries = max_retries
        self._backoff = backoff_seconds
        self._timeout = call_timeout_seconds
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop: asyncio.Event | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._sessions: dict[str, ClientSession] = {}
        self._tool_server: dict[str, str] = {}
        self._tool_specs: dict[str, dict[str, Any]] = {}

    # --------------------------------------------------------------- lifecycle

    def start(self) -> ToolGateway:
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run_loop, name="mcp-gateway", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=60)
        if self._startup_error is not None:
            raise RuntimeError("MCP gateway failed to start") from self._startup_error
        if not self._ready.is_set():
            raise RuntimeError("MCP gateway did not start in time")
        return self

    def close(self) -> None:
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread is not None:
            self._thread.join(timeout=15)
        self._thread = None
        self._loop = None
        self._sessions = {}

    def __enter__(self) -> ToolGateway:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        except BaseException as exc:  # surfaced to start()
            self._startup_error = exc
            self._ready.set()
        finally:
            loop.close()

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        async with AsyncExitStack() as stack:
            for name, endpoint in self._endpoints.items():
                session = await self._connect(stack, endpoint)
                self._sessions[name] = session
                listing = await session.list_tools()
                for tool in listing.tools:
                    if tool.name in self._tool_server:
                        raise RuntimeError(f"Tool name {tool.name!r} is served twice")
                    self._tool_server[tool.name] = name
                    self._tool_specs[tool.name] = {
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": tool.inputSchema,
                    }
            self._ready.set()
            await self._stop.wait()

    @staticmethod
    async def _connect(stack: AsyncExitStack, endpoint: Endpoint) -> ClientSession:
        if isinstance(endpoint, InMemoryEndpoint):
            return await stack.enter_async_context(
                create_connected_server_and_client_session(endpoint.server)
            )
        parameters = StdioServerParameters(
            command=endpoint.command,
            args=list(endpoint.args),
            env=dict(endpoint.env) if endpoint.env is not None else None,
        )
        read, write = await stack.enter_async_context(stdio_client(parameters))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        return session

    def _submit(self, coroutine: Any) -> Any:
        if self._loop is None or not self._ready.is_set():
            coroutine.close()
            raise GatewayNotStarted("Call start() before using the gateway")
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()

    # ------------------------------------------------------------------ lookup

    def tool_specs(self, role: str) -> list[dict[str, Any]]:
        """Name, description and input schema of each tool the role may call."""
        allowed = self._allowlist.get(role, frozenset())
        return [spec for name, spec in sorted(self._tool_specs.items()) if name in allowed]

    def langchain_tools(self, role: str) -> list[Any]:
        """The role's tools as LangChain tools, for binding to a chat model.

        Used to hand a real model its tool schemas. Calls still go through
        ``call`` so the allow-list, identity and audit always apply.
        """
        from langchain_mcp_adapters.tools import load_mcp_tools

        allowed = self._allowlist.get(role, frozenset())

        async def load() -> list[Any]:
            tools: list[Any] = []
            for session in self._sessions.values():
                tools.extend(await load_mcp_tools(session))
            return [tool for tool in tools if tool.name in allowed]

        return self._submit(load())

    # ------------------------------------------------------------------- calls

    def call(self, role: str, call: ToolCall, caller: Caller) -> ToolOutcome:
        return self.call_many(role, [call], caller)[0]

    def call_many(self, role: str, calls: list[ToolCall], caller: Caller) -> list[ToolOutcome]:
        """Run independent tool calls side by side and return them in order."""
        return self.call_batch([(role, call) for call in calls], caller)

    def call_batch(self, items: list[tuple[str, ToolCall]], caller: Caller) -> list[ToolOutcome]:
        """Run independent calls from several agent roles side by side, in order.

        Each call is still checked against its own role's allow-list.
        """

        # The calls run on the gateway's event loop thread; their spans are
        # parented to the span that is current here.
        parent = capture_context()

        async def run_all() -> list[ToolOutcome]:
            return list(
                await asyncio.gather(
                    *(self._traced_call(role, call, caller, parent) for role, call in items)
                )
            )

        outcomes = self._submit(run_all())
        for (role, _), outcome in zip(items, outcomes, strict=True):
            self._audit(role, outcome, caller)
            metrics().record_tool(outcome.tool, outcome.status, outcome.category)
        return outcomes

    async def _traced_call(
        self, role: str, call: ToolCall, caller: Caller, parent: Any
    ) -> ToolOutcome:
        with start_span(
            "tool.call",
            {
                "tool.name": call.tool,
                "tool.call_id": call.call_id,
                "agent.role": role,
                "request_id": caller.request_id,
                "tool.arguments": call.arguments,
                "openinference.span.kind": "TOOL",
            },
            parent=parent,
        ) as span:
            outcome = await self._call(role, call, caller)
            provenance = outcome.payload.get("provenance") or {}
            set_attributes(
                span,
                {
                    "tool.status": outcome.status,
                    "tool.category": outcome.category,
                    "tool.attempts": outcome.attempts,
                    "tool.status_checks": outcome.payload.get("status_checks", 0),
                    "tool.recovered_after": outcome.payload.get("recovered_after"),
                    "elapsed_ms": outcome.elapsed_ms,
                    "query_ids": list(provenance.get("query_ids", [])),
                    "document_ids": list(provenance.get("document_ids", [])),
                    "index_version": provenance.get("index_version"),
                    "catalog_version": provenance.get("catalog_version"),
                },
            )
            if outcome.category == "stop" and outcome.status not in ("denied", "tool_not_allowed"):
                mark_error(span, outcome.status)
            return outcome

    async def _call(self, role: str, call: ToolCall, caller: Caller) -> ToolOutcome:
        started = time.perf_counter()

        def outcome(
            status: str,
            category: Category,
            payload: dict[str, Any] | None = None,
            message: str | None = None,
            attempts: int = 0,
        ) -> ToolOutcome:
            return ToolOutcome(
                call_id=call.call_id,
                tool=call.tool,
                arguments=call.arguments,
                status=status,
                category=category,
                payload=payload or {},
                message=message,
                attempts=attempts,
                elapsed_ms=int((time.perf_counter() - started) * 1000),
            )

        server = self._tool_server.get(call.tool)
        if server is None:
            return outcome("unknown_tool", "stop", message=f"Unknown tool: {call.tool}")
        if call.tool not in self._allowlist.get(role, frozenset()):
            return outcome(
                "tool_not_allowed", "stop", message=f"Role {role} may not call {call.tool}"
            )

        session = self._sessions[server]
        meta = {AUTHORIZATION_META: caller.access_token, REQUEST_ID_META: caller.request_id}
        lookup = WRITE_STATUS_LOOKUP.get(call.tool) if call.tool in WRITE_TOOLS else None
        if call.tool in WRITE_TOOLS and lookup is None:
            retries = 0
        else:
            retries = self._max_retries
        last: ToolOutcome | None = None
        checks = 0
        for attempt in range(1, retries + 2):
            try:
                raw = await session.call_tool(
                    call.tool,
                    call.arguments,
                    read_timeout_seconds=timedelta(seconds=self._timeout),
                    meta=meta,
                )
            except Exception as exc:  # transport failure or timeout
                last = outcome(
                    "transport_error", "retryable", message=type(exc).__name__, attempts=attempt
                )
            else:
                last = self._interpret(raw, outcome, attempt)
            if last.category != "retryable":
                break
            if lookup is not None:
                # The write may have gone through before the failure: ask first.
                checks += 1
                found = await self._lookup_status(lookup, call, meta)
                if found is not None:
                    recovered = {**found, "recovered_after": last.status, "status_checks": checks}
                    return outcome("ok", "result", recovered, attempts=attempt)
            if attempt > retries:
                break
            await asyncio.sleep(self._backoff * 2 ** (attempt - 1))
        assert last is not None
        if checks:
            last = outcome(
                last.status,
                last.category,
                {**last.payload, "status_checks": checks},
                last.message,
                last.attempts,
            )
        return last

    async def _lookup_status(
        self, lookup: tuple[str, str], call: ToolCall, meta: dict[str, str]
    ) -> dict[str, Any] | None:
        """The stored result of a write, from its status tool; None if it is not there."""
        status_tool, key = lookup
        server = self._tool_server.get(status_tool)
        action_id = call.arguments.get(key)
        if server is None or not action_id:
            return None
        try:
            raw = await self._sessions[server].call_tool(
                status_tool,
                {key: action_id},
                read_timeout_seconds=timedelta(seconds=self._timeout),
                meta=meta,
            )
        except Exception:  # the lookup failing proves nothing either way
            return None
        payload = raw.structuredContent
        if raw.isError or not isinstance(payload, dict) or payload.get("status") != "ok":
            return None
        return dict(payload)

    @staticmethod
    def _interpret(raw: Any, outcome: Any, attempt: int) -> ToolOutcome:
        text = " ".join(getattr(block, "text", "") for block in raw.content)
        if raw.isError:
            if "validation error" in text:
                # The server rejected the argument types before the tool ran.
                return outcome(
                    "invalid_request",
                    "correctable",
                    message="Arguments do not match the tool's input schema",
                    attempts=attempt,
                )
            return outcome("error", "stop", message="The tool failed", attempts=attempt)
        payload = raw.structuredContent
        if payload is None:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                return outcome(
                    "error", "stop", message="The tool returned no JSON", attempts=attempt
                )
        status = str(payload.get("status", "error"))
        return outcome(status, classify(payload), payload, payload.get("message"), attempt)

    def _audit(self, role: str, outcome: ToolOutcome, caller: Caller) -> None:
        provenance = outcome.payload.get("provenance") or {}
        self._store.audit(
            caller.request_id,
            caller.user_id,
            role,
            "tool_call",
            {
                "call_id": outcome.call_id,
                "tool": outcome.tool,
                "arguments": outcome.arguments,
                "status": outcome.status,
                "category": outcome.category,
                "attempts": outcome.attempts,
                "status_checks": outcome.payload.get("status_checks", 0),
                "recovered_after": outcome.payload.get("recovered_after"),
                "elapsed_ms": outcome.elapsed_ms,
                "query_ids": list(provenance.get("query_ids", [])),
                "scope_applied": provenance.get("scope_applied", "")
                or provenance.get("filters_applied", ""),
                "document_ids": list(provenance.get("document_ids", [])),
                "index_version": provenance.get("index_version", ""),
            },
        )
