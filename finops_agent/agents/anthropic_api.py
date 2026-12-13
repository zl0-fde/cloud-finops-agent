"""A reasoner that calls Claude directly on the Claude API, behind the ``Reasoner`` interface.

It mirrors ``BedrockReasoner``: the task's system prompt comes from ``prompts.py``,
the payload is sent as JSON, and the reply must be plain text that the caller
validates against the task's schema. Errors carry the exception type only, never
the prompt, the payload, the API key or the SDK's message.

Differences from the Bedrock adapter, because of how current models behave:

- No ``temperature``: current models reject non-default sampling parameters.
  Determinism comes from the checks in code (schema, figures, citations).
- Thinking is on by default on current models, so the reply may hold thinking
  blocks; only the text blocks are read. ``effort`` sets how much it thinks.
- A safety refusal (``stop_reason == "refusal"``) is an unusable reply. With
  ``refusal_fallback`` the API itself retries the request on another model
  (server-side fallback, beta); the reply then names the model that answered.

The client is injected; ``agents/factory.py`` builds the real one. The SDK is
not imported here, so this module loads without the ``anthropic`` package.
"""

from __future__ import annotations

import json
from typing import Any

from finops_agent.agents.bedrock import ModelCallFailed
from finops_agent.agents.prompts import PROMPTS
from finops_agent.agents.reasoner import ModelReply

EFFORTS = ("low", "medium", "high", "xhigh", "max")
FALLBACK_BETA = "server-side-fallback-2026-07-01"

__all__ = ["AnthropicReasoner", "ModelCallFailed"]


def _get(item: Any, name: str, default: Any = None) -> Any:
    """Read a field from an SDK object or a plain dict (the tests use dicts)."""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


class AnthropicReasoner:
    def __init__(
        self,
        client: Any,
        model_id: str,
        *,
        prompts: dict[str, str] | None = None,
        max_tokens: int = 4096,
        effort: str | None = "low",
        refusal_fallback: bool = False,
        max_payload_chars: int = 40_000,
    ) -> None:
        if not model_id.strip() or not 256 <= max_tokens <= 16_000:
            raise ValueError("A model id and max_tokens between 256 and 16000 are required")
        if effort is not None and effort not in EFFORTS:
            raise ValueError(f"effort must be one of {EFFORTS} or None")
        self.model_id = model_id
        self._client = client
        self._prompts = prompts or PROMPTS
        self._max_tokens = max_tokens
        self._effort = effort
        self._refusal_fallback = refusal_fallback
        self._max_payload_chars = max_payload_chars

    def _request(self, system: str, body: str) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": self._max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": body}],
        }
        if self._effort is not None:
            request["output_config"] = {"effort": self._effort}
        if self._refusal_fallback:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"
        return request

    def complete(self, task: str, payload: dict[str, Any]) -> ModelReply:
        system = self._prompts.get(task)
        if system is None:
            raise ModelCallFailed(f"No prompt for task {task!r}")
        body = json.dumps(payload, ensure_ascii=False, default=str)
        if len(body) > self._max_payload_chars:
            raise ModelCallFailed("The payload is larger than the configured budget")
        request = self._request(system, body)
        messages = self._client.beta.messages if self._refusal_fallback else self._client.messages
        try:
            response = messages.create(**request)
        except Exception as exc:
            raise ModelCallFailed(f"Claude API call failed: {type(exc).__name__}") from None

        stop = _get(response, "stop_reason")
        if stop == "refusal":
            details = _get(response, "stop_details")
            category = _get(details, "category") if details is not None else None
            raise ModelCallFailed(f"The model declined the request: {category or 'unspecified'}")
        if stop not in ("end_turn", "stop_sequence"):
            raise ModelCallFailed(f"Reply stopped early: {stop}")
        blocks = _get(response, "content") or []
        if any(_get(block, "type") == "tool_use" for block in blocks):
            raise ModelCallFailed("The model asked to use a tool; tools are called by code")
        text = "".join(
            _get(block, "text") or "" for block in blocks if _get(block, "type") == "text"
        ).strip()
        usage = _get(response, "usage")
        return ModelReply(
            text=text,
            # With a server-side fallback, another model may have answered.
            model_id=str(_get(response, "model") or self.model_id),
            input_tokens=int(_get(usage, "input_tokens") or 0),
            output_tokens=int(_get(usage, "output_tokens") or 0),
        )
