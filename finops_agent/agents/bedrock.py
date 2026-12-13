"""The production reasoner: one model on Amazon Bedrock, behind the ``Reasoner`` interface.

Each task's system prompt comes from ``prompts.py``; the payload is sent as
JSON. The reply must be plain text (no tool use, not truncated); the caller
validates it against the task's schema. Errors carry the exception type only,
never the prompt, the payload or the SDK's message.

It is tested with a fake client only. Nothing in this repository calls Bedrock.
"""

from __future__ import annotations

import json
from typing import Any

from finops_agent.agents.prompts import PROMPTS
from finops_agent.agents.reasoner import ModelReply


class ModelCallFailed(ValueError):
    """The call failed or the reply cannot be used. Treated like an invalid reply."""


class BedrockReasoner:
    def __init__(
        self,
        client: Any,
        model_id: str,
        *,
        prompts: dict[str, str] | None = None,
        max_tokens: int = 1024,
        max_payload_chars: int = 40_000,
    ) -> None:
        if not model_id.strip() or not 128 <= max_tokens <= 8192:
            raise ValueError("A model id and max_tokens between 128 and 8192 are required")
        self.model_id = model_id
        self._client = client
        self._prompts = prompts or PROMPTS
        self._max_tokens = max_tokens
        self._max_payload_chars = max_payload_chars

    def complete(self, task: str, payload: dict[str, Any]) -> ModelReply:
        system = self._prompts.get(task)
        if system is None:
            raise ModelCallFailed(f"No prompt for task {task!r}")
        body = json.dumps(payload, ensure_ascii=False, default=str)
        if len(body) > self._max_payload_chars:
            raise ModelCallFailed("The payload is larger than the configured budget")
        try:
            response = self._client.converse(
                modelId=self.model_id,
                system=[{"text": system}],
                messages=[{"role": "user", "content": [{"text": body}]}],
                inferenceConfig={"maxTokens": self._max_tokens, "temperature": 0.0},
            )
        except Exception as exc:
            raise ModelCallFailed(f"Bedrock call failed: {type(exc).__name__}") from None
        if response.get("stopReason") not in ("end_turn", "stop_sequence"):
            raise ModelCallFailed(f"Reply stopped early: {response.get('stopReason')}")
        blocks = response["output"]["message"]["content"]
        if any("toolUse" in block for block in blocks):
            raise ModelCallFailed("The model asked to use a tool; tools are called by code")
        usage = response.get("usage") or {}
        return ModelReply(
            text="".join(block.get("text", "") for block in blocks).strip(),
            model_id=self.model_id,
            input_tokens=int(usage.get("inputTokens") or 0),
            output_tokens=int(usage.get("outputTokens") or 0),
        )
