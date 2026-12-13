"""Adapter between a hosted agent runtime's invocation and ``AgentService``.

The hosted runtime calls one entry point with a JSON payload and the request
headers. This adapter maps that call to ask / reply / review. It does not
import the hosting SDK, so its contract is tested offline; wiring it to the
SDK's entry-point decorator is a few lines in the deployment package.

Assumptions, not verified against a live runtime: the runtime's JWT authorizer
has already checked the caller's token and forwards it in the ``Authorization``
header, and the runtime session id is used as the thread id. The service
verifies the token again, so a missing or forged header is still rejected.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from finops_agent.identity.tokens import InvalidToken
from finops_agent.runtime.service import AgentService, NothingToResume


class Invocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["ask", "reply", "review"] = "ask"
    question: str | None = Field(default=None, max_length=2000)
    text: str | None = Field(default=None, max_length=500)
    decision: dict[str, Any] | None = None


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


class AgentCoreEntry:
    def __init__(self, service: AgentService) -> None:
        self._service = service

    def invoke(
        self, payload: Mapping[str, Any], headers: Mapping[str, str], session_id: str | None
    ) -> dict[str, Any]:
        authorization = next(
            (value for key, value in headers.items() if key.lower() == "authorization"), ""
        )
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return _error("unauthenticated", "A bearer token is required")
        try:
            call = Invocation.model_validate(dict(payload))
        except ValidationError as error:
            fields = ", ".join(
                ".".join(str(part) for part in item["loc"]) or "payload"
                for item in error.errors(include_input=False, include_url=False)
            )
            return _error("invalid_request", f"Invalid fields: {fields}")
        try:
            if call.action == "ask":
                if not call.question:
                    return _error("invalid_request", "question is required")
                response = self._service.ask(token, call.question, session_id)
            elif not session_id:
                return _error("invalid_request", "a session id is required to resume")
            elif call.action == "reply":
                if not call.text:
                    return _error("invalid_request", "text is required")
                response = self._service.reply(token, session_id, call.text)
            else:
                if not call.decision:
                    return _error("invalid_request", "decision is required")
                response = self._service.review(token, session_id, call.decision)
        except InvalidToken as exc:
            return _error("unauthenticated", str(exc))
        except NothingToResume:
            return _error("nothing_to_resume", "This session is not waiting for that input.")
        return {"ok": True, "response": asdict(response)}
