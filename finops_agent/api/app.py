"""FastAPI app: questions, clarification replies, proposal review, tasks, versions.

Every endpoint except the health check needs a bearer token; the service
verifies it (signature, issuer, audience, expiry) before anything runs. The
request bodies forbid unknown fields, so a client cannot slip in a user, role
or scope. Endpoints are plain ``def``: the agent is synchronous and FastAPI
runs them in its thread pool.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Annotated, Any, Protocol

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from finops_agent.contracts.proposal import ProposalEdit
from finops_agent.identity.tokens import InvalidToken
from finops_agent.runtime.service import AgentService, NothingToResume, TaskNotFound

_THREAD_ID = r"^[A-Za-z0-9_-]{1,64}$"


class AskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    thread_id: str | None = Field(default=None, pattern=_THREAD_ID)


class ReplyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=500)


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(pattern=r"^(submit|discard)$")
    proposal_ids: list[str] = Field(default_factory=list, max_length=20)
    edits: dict[str, ProposalEdit] = Field(default_factory=dict)


class Runtime(Protocol):
    service: AgentService

    def close(self) -> None: ...


def _bearer(authorization: Annotated[str | None, Header()] = None) -> str:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="A bearer token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token.strip()


def _service(request: Request) -> AgentService:
    return request.app.state.runtime.service


Token = Annotated[str, Depends(_bearer)]
Agent = Annotated[AgentService, Depends(_service)]


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def create_app(runtime_factory: Callable[[], Runtime]) -> FastAPI:
    """Build the app. ``runtime_factory`` is called once at start-up."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        runtime = runtime_factory()
        app.state.runtime = runtime
        try:
            yield
        finally:
            runtime.close()

    app = FastAPI(title="FinOps Agent", version="2", lifespan=lifespan)

    @app.exception_handler(InvalidToken)
    def invalid_token(_: Request, exc: InvalidToken) -> JSONResponse:
        return JSONResponse(
            status_code=401,
            content={"detail": f"Invalid token: {exc}"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(NothingToResume)
    def nothing_to_resume(_: Request, exc: NothingToResume) -> JSONResponse:
        return JSONResponse(
            status_code=409, content={"detail": "This thread is not waiting for that input."}
        )

    @app.exception_handler(TaskNotFound)
    def task_not_found(_: Request, exc: TaskNotFound) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": "Task not found."})

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/versions")
    def versions(token: Token, agent: Agent) -> dict[str, Any]:
        agent.verify(token)
        return agent.versions()

    @app.post("/v1/questions")
    def ask(body: AskBody, token: Token, agent: Agent) -> dict[str, Any]:
        return asdict(agent.ask(token, body.question, body.thread_id))

    @app.post("/v1/questions/stream")
    def ask_stream(body: AskBody, token: Token, agent: Agent) -> StreamingResponse:
        events = agent.ask_stream(token, body.question, body.thread_id)
        # Pull the first event now: a bad token fails with 401, not inside the stream.
        first = next(events)

        def stream() -> Iterator[str]:
            for kind, data in [first, *events]:
                yield _sse(kind, asdict(data) if kind == "result" else data)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.post("/v1/threads/{thread_id}/reply")
    def reply(thread_id: str, body: ReplyBody, token: Token, agent: Agent) -> dict[str, Any]:
        return asdict(agent.reply(token, thread_id, body.text))

    @app.post("/v1/threads/{thread_id}/review")
    def review(thread_id: str, body: ReviewBody, token: Token, agent: Agent) -> dict[str, Any]:
        return asdict(agent.review(token, thread_id, body.model_dump(exclude_none=True)))

    @app.get("/v1/tasks/{request_id}")
    def task(request_id: str, token: Token, agent: Agent) -> dict[str, Any]:
        """A task with its evidence and audit trail: for its owner or an admin."""
        return agent.task(token, request_id)

    return app
