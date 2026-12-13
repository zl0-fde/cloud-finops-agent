"""Token and time per step of one request, from its model and tool call records."""

from __future__ import annotations

from typing import Any


def usage_summary(
    model_calls: list[dict[str, Any]], tool_calls: list[dict[str, Any]]
) -> dict[str, Any]:
    by_node: dict[str, dict[str, int]] = {}
    for call in model_calls:
        entry = by_node.setdefault(
            call["node"], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "elapsed_ms": 0}
        )
        entry["calls"] += 1
        entry["input_tokens"] += int(call.get("input_tokens") or 0)
        entry["output_tokens"] += int(call.get("output_tokens") or 0)
        entry["elapsed_ms"] += int(call.get("elapsed_ms") or 0)
    by_agent: dict[str, dict[str, int]] = {}
    for call in tool_calls:
        entry = by_agent.setdefault(call["agent"], {"calls": 0, "elapsed_ms": 0, "attempts": 0})
        entry["calls"] += 1
        entry["elapsed_ms"] += int(call.get("elapsed_ms") or 0)
        entry["attempts"] += int(call.get("attempts") or 0)
    return {
        "model": by_node,
        "tools": by_agent,
        "input_tokens": sum(item["input_tokens"] for item in by_node.values()),
        "output_tokens": sum(item["output_tokens"] for item in by_node.values()),
        "model_calls": len(model_calls),
        "tool_calls": len(tool_calls),
    }
