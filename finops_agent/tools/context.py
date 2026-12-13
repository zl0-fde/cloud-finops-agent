"""Request metadata the gateway attaches to every MCP tool call.

The values travel in the MCP request's ``_meta`` field. They are set by gateway
code, never by the model: the model only fills the tool's arguments.
"""

from __future__ import annotations

from typing import Any

AUTHORIZATION_META = "finops/authorization"
REQUEST_ID_META = "finops/request_id"


def meta_value(context: Any, key: str) -> str | None:
    """Read one metadata value from a FastMCP ``Context``."""
    meta = getattr(getattr(context, "request_context", None), "meta", None)
    extra = getattr(meta, "model_extra", None) or {}
    value = extra.get(key)
    return value if isinstance(value, str) and value else None
