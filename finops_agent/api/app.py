"""FastAPI app: questions, clarification replies, proposal review, tasks, memory, versions.

Every endpoint except the health check needs a bearer token; the service
verifies it (signature, issuer, audience, expiry) before anything runs. The
request bodies forbid unknown fields, so a client cannot slip in a user, role
or scope. Endpoints are plain ``def``: the agent is synchronous and FastAPI
runs them in its thread pool.

``demo_login=True`` adds ``/demo/users`` and ``/demo/login``, which hand out a
token for one of the preset demo users without a password. That is for a demo
only: it is off by default, ``serve.py`` turns it on only with
``FINOPS_DEMO_LOGIN=1``, and on a public address it must sit behind another
layer of authentication (see ``deploy/``).
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Annotated, Any, Protocol

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from finops_agent.contracts.proposal import ProposalEdit
from finops_agent.contracts.query import CostBasis
from finops_agent.identity.directory import NotAuthorized
from finops_agent.identity.seed import DEMO_USERS
from finops_agent.identity.tokens import InvalidToken
from finops_agent.observability.logs import http_request_id, log_event
from finops_agent.observability.metrics import CONTENT_TYPE, metrics
from finops_agent.runtime.guard import LimitExceeded
from finops_agent.runtime.service import (
    AgentService,
    MemoryUnavailable,
    NotAdmin,
    NothingToResume,
    PreferenceRejected,
    TaskNotFound,
)

_THREAD_ID = r"^[A-Za-z0-9_-]{1,64}$"
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_BODY_BYTES = 64 * 1024
_access_log = logging.getLogger("finops_agent.http")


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


class PreferencesBody(BaseModel):
    """The whole of the caller's preferences: a field left out or null is cleared."""

    model_config = ConfigDict(extra="forbid")

    default_project_id: str | None = Field(default=None, max_length=64)
    default_cost_basis: CostBasis | None = None


class GradeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: str = Field(pattern=r"^(correct|incorrect)$")
    note: str = Field(default="", max_length=2000)


class AcknowledgeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=2000)


class DemoLoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=128)


DEMO_TOKEN_TTL_SECONDS = 8 * 3600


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


def _freshness(runtime: Any) -> list[dict[str, Any]] | None:
    check = getattr(runtime, "freshness", None)
    if check is None:
        return None
    try:
        return check()
    except Exception:
        _access_log.warning("data freshness could not be read")
        return None


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def create_app(
    runtime_factory: Callable[[], Runtime],
    *,
    demo_login: bool = False,
    auth_config: dict[str, str] | None = None,
) -> FastAPI:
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

    @app.middleware("http")
    async def request_context(request: Request, call_next: Any) -> Any:
        """X-Request-ID in and out, a size limit on bodies, one access log line."""
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex
        token = http_request_id.set(request_id)
        started = time.perf_counter()
        status = 500
        try:
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
                response: Any = JSONResponse(
                    status_code=413, content={"detail": "The request body is too large."}
                )
            else:
                response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "no-referrer")
            return response
        finally:
            route = request.scope.get("route")
            if request.url.path not in ("/healthz", "/readyz", "/metrics"):
                log_event(
                    _access_log,
                    "http request",
                    method=request.method,
                    # The route template, not the path: no ids from the URL in the log.
                    path=getattr(route, "path", "static" if status < 400 else "unmatched"),
                    status=status,
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                )
            http_request_id.reset(token)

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

    @app.exception_handler(MemoryUnavailable)
    def memory_unavailable(_: Request, exc: MemoryUnavailable) -> JSONResponse:
        return JSONResponse(
            status_code=503, content={"detail": "Long-term memory is not enabled here."}
        )

    @app.exception_handler(PreferenceRejected)
    def preference_rejected(_: Request, exc: PreferenceRejected) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(LimitExceeded)
    def limit_exceeded(_: Request, exc: LimitExceeded) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            content={"detail": str(exc), "reason": exc.reason},
            headers={"Retry-After": str(exc.retry_after)},
        )

    @app.exception_handler(NotAdmin)
    def not_admin(_: Request, exc: NotAdmin) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": "Admins only."})

    @app.exception_handler(NotAuthorized)
    def not_authorized(_: Request, exc: NotAuthorized) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": f"No access: {exc}."})

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(request: Request) -> JSONResponse:
        """Whether every dependency answers: database, checkpoints, memory, data, index."""
        runtime = request.app.state.runtime
        checker = getattr(runtime, "ready", None)
        checks = checker() if checker else {}
        ready = all(checks.values())
        content: dict[str, Any] = {"status": "ready" if ready else "not_ready", "checks": checks}
        # Late cost data is reported, but does not make the service unready.
        freshness = _freshness(runtime)
        if freshness is not None:
            content["data_freshness"] = freshness
        return JSONResponse(status_code=200 if ready else 503, content=content)

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint(request: Request) -> Response:
        for row in _freshness(request.app.state.runtime) or []:
            metrics().data_months_behind.labels(row["provider"]).set(row["months_behind"])
        return Response(metrics().exposition(), media_type=CONTENT_TYPE)

    sign_in = auth_config or {"mode": "demo" if demo_login else "none"}

    @app.get("/v1/auth/config")
    def auth() -> dict[str, str]:
        """How the UI signs users in. Public, and holds no secret."""
        return sign_in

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

    # --------------------------------------------------------------- memory
    # A user reads, changes and deletes only their own memory: the user id comes
    # from the verified token and there is no user parameter anywhere.

    @app.get("/v1/memory")
    def memory(token: Token, agent: Agent) -> dict[str, Any]:
        return agent.memory(token)

    @app.put("/v1/memory/preferences")
    def set_preferences(body: PreferencesBody, token: Token, agent: Agent) -> dict[str, Any]:
        return agent.set_preferences(
            token,
            default_project_id=body.default_project_id,
            default_cost_basis=body.default_cost_basis,
        )

    @app.delete("/v1/memory")
    def forget(token: Token, agent: Agent) -> dict[str, Any]:
        return agent.forget(token)

    # ------------------------------------------------------- quality review
    # Admins grade the daily sample and every high-risk proposal
    # (python -m finops_agent.evals.sampling fills the queue).

    @app.get("/v1/admin/reviews")
    def reviews(token: Token, agent: Agent, status: str = "pending") -> list[dict[str, Any]]:
        if status not in ("pending", "correct", "incorrect", "all"):
            raise HTTPException(status_code=422, detail="Unknown status.")
        return agent.reviews(token, None if status == "all" else status)

    @app.get("/v1/me")
    def me(token: Token, agent: Agent) -> dict[str, Any]:
        """Who the caller is to this API: id, role and data scope."""
        return agent.me(token)

    @app.get("/v1/anomalies")
    def anomalies(token: Token, agent: Agent, status: str = "open") -> list[dict[str, Any]]:
        """Cost anomalies in the caller's data scope (``status``: open, acknowledged, all)."""
        if status not in ("open", "acknowledged", "all"):
            raise HTTPException(status_code=422, detail="Unknown status.")
        return agent.anomalies(token, None if status == "all" else status)

    @app.post("/v1/anomalies/{anomaly_id}/acknowledge")
    def acknowledge(
        anomaly_id: str, body: AcknowledgeBody, token: Token, agent: Agent
    ) -> dict[str, str]:
        agent.acknowledge_anomaly(token, anomaly_id, body.note)
        return {"anomaly_id": anomaly_id, "status": "acknowledged"}

    @app.get("/v1/admin/savings")
    def savings(token: Token, agent: Agent) -> dict[str, Any]:
        """Estimated against measured savings of carried-out proposals."""
        return agent.savings(token)

    @app.post("/v1/admin/reviews/{request_id}")
    def grade(request_id: str, body: GradeBody, token: Token, agent: Agent) -> dict[str, str]:
        agent.grade(token, request_id, body.verdict == "correct", body.note)
        return {"request_id": request_id, "verdict": body.verdict}

    if demo_login:
        users = {user.user_id: user for user in DEMO_USERS}

        @app.get("/demo/users")
        def demo_users() -> list[dict[str, str]]:
            return [{"user_id": user.user_id, "note": user.note} for user in DEMO_USERS]

        @app.post("/demo/login")
        def demo_log_in(body: DemoLoginBody, request: Request) -> dict[str, Any]:
            """A token for one of the preset demo users. No other user can be named."""
            user = users.get(body.user_id)
            if user is None:
                raise HTTPException(status_code=404, detail="Not a demo user.")
            token = request.app.state.runtime.token_for(user, ttl_seconds=DEMO_TOKEN_TTL_SECONDS)
            return {
                "access_token": token,
                "token_type": "bearer",
                "expires_in": DEMO_TOKEN_TTL_SECONDS,
                "user_id": user.user_id,
                "note": user.note,
            }

    return app
