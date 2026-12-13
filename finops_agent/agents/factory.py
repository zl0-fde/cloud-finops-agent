"""Builds the two model roles from environment variables.

``FINOPS_MODEL_PROVIDER`` picks the implementation:

- ``scripted`` (default): the rule-based ``ScriptedReasoner``; no network, no cost.
- ``anthropic``: ``AnthropicReasoner`` on the Claude API. The SDK reads the key
  from ``ANTHROPIC_API_KEY``; this module never reads, logs or returns it.
- ``bedrock``: the existing ``BedrockReasoner`` over the Converse API.

Model ids come from ``FINOPS_SONNET_MODEL_ID`` / ``FINOPS_HAIKU_MODEL_ID`` (the
same names the AgentCore package uses). Defaults exist only for ``anthropic``.
The SDKs are imported only when their provider is chosen.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from finops_agent.agents.reasoner import Reasoner
from finops_agent.agents.scripted import ScriptedReasoner

PROVIDERS = ("scripted", "anthropic", "bedrock")
DEFAULT_ANTHROPIC_MODELS = {"sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
_ROLE_ENV = {"sonnet": "FINOPS_SONNET_MODEL_ID", "haiku": "FINOPS_HAIKU_MODEL_ID"}


def _flag(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def model_ids_from_env(provider: str, env: Mapping[str, str]) -> dict[str, str]:
    ids: dict[str, str] = {}
    for role, name in _ROLE_ENV.items():
        value = (env.get(name) or "").strip()
        if not value and provider == "anthropic":
            value = DEFAULT_ANTHROPIC_MODELS[role]
        if not value:
            raise ValueError(f"{name} is required for provider {provider!r}")
        ids[role] = value
    return ids


def build_models(
    env: Mapping[str, str] | None = None, *, client: Any = None
) -> dict[str, Reasoner]:
    """The ``{"haiku": ..., "sonnet": ...}`` models for ``build_local_runtime(models=...)``.

    ``client`` replaces the SDK client (for tests).
    """
    env = os.environ if env is None else env
    provider = (env.get("FINOPS_MODEL_PROVIDER") or "scripted").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"FINOPS_MODEL_PROVIDER must be one of {PROVIDERS}")
    if provider == "scripted":
        return {
            "haiku": ScriptedReasoner("scripted-haiku"),
            "sonnet": ScriptedReasoner("scripted-sonnet"),
        }

    ids = model_ids_from_env(provider, env)
    max_tokens = int(env.get("FINOPS_MODEL_MAX_TOKENS") or 4096)

    if provider == "bedrock":
        from finops_agent.agents.bedrock import BedrockReasoner

        if client is None:
            import boto3

            client = boto3.client("bedrock-runtime", region_name=env.get("AWS_REGION") or None)
        bedrock_max = min(max_tokens, 8192)
        return {role: BedrockReasoner(client, ids[role], max_tokens=bedrock_max) for role in ids}

    from finops_agent.agents.anthropic_api import AnthropicReasoner

    if client is None:
        import anthropic

        client = anthropic.Anthropic(
            timeout=float(env.get("FINOPS_MODEL_TIMEOUT_SECONDS") or 120), max_retries=2
        )
    effort = (env.get("FINOPS_MODEL_EFFORT") or "low").strip().lower()
    effort_or_none = None if effort in ("", "default", "none") else effort
    # Server-side refusal fallback is offered on the larger Claude models, not on Haiku.
    fallback = _flag(env.get("FINOPS_REFUSAL_FALLBACK"), True)
    return {
        role: AnthropicReasoner(
            client,
            ids[role],
            max_tokens=max_tokens,
            effort=effort_or_none,
            refusal_fallback=fallback and role == "sonnet",
        )
        for role in ids
    }
