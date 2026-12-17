"""Prometheus metrics: what the spec's online targets are measured with.

Served at ``/metrics`` (keep it off the public address; ``deploy/Caddyfile``
blocks it there). Labels are bounded: tool names, model ids, intents, statuses.
Never a user id, a question or an amount.

- ``finops_requests_total{action,status,intent}``: task completion rate.
- ``finops_request_seconds{kind}``: P95 latency; ``simple`` (lookup, policy) under
  10 s, ``multi_step`` under 30 s.
- ``finops_tool_calls_total{tool,outcome}``: tool failure rate; alert above 5 % over
  5 minutes.
- ``finops_model_calls_total{model,ok}``, ``finops_model_tokens_total{model,direction}``:
  token use per model.
- ``finops_model_cost_usd_total{model}``: estimated spend, only for models with a
  price in ``FINOPS_MODEL_PRICES``.
- ``finops_data_months_behind{provider}``: cost data published later than its
  deadline (``observability/freshness.py``); alert when above 0.
- ``finops_rate_limited_total{reason}``: requests refused by the rate limit or the
  daily token budget.

Prices are not built in: they change. ``FINOPS_MODEL_PRICES`` is JSON,
``{"<model id>": [<USD per million input tokens>, <USD per million output tokens>]}``,
taken from the provider's current price list.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

SIMPLE_INTENTS = frozenset({"simple_lookup", "policy_question", "out_of_scope"})
_TOOL_RESULTS = frozenset({"ok", "no_data", "period_not_closed", "needs_clarification"})

CONTENT_TYPE = CONTENT_TYPE_LATEST


def tool_outcome(status: str, category: str) -> str:
    """``result`` / ``denied`` / ``invalid`` / ``failed``: only ``failed`` is a tool failure.

    A refusal for lack of access and a request the model got wrong are not
    failures of the tool; a timeout, an unavailable service or an error is.
    """
    if status in _TOOL_RESULTS:
        return "result"
    if status in ("denied", "tool_not_allowed"):
        return "denied"
    if status == "invalid_request":
        return "invalid"
    return "failed"


def _prices(raw: str | None) -> dict[str, tuple[float, float]]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(model): (float(pair[0]), float(pair[1])) for model, pair in data.items()}
    except (ValueError, TypeError, IndexError, AttributeError):
        return {}


class Metrics:
    def __init__(self, prices: dict[str, tuple[float, float]] | None = None) -> None:
        self.registry = CollectorRegistry()
        self.prices = (
            prices if prices is not None else _prices(os.environ.get("FINOPS_MODEL_PRICES"))
        )
        self.requests = Counter(
            "finops_requests_total",
            "Requests answered, by action, final status and intent",
            ["action", "status", "intent"],
            registry=self.registry,
        )
        self.request_seconds = Histogram(
            "finops_request_seconds",
            "Wall time of one request, by kind",
            ["kind"],
            buckets=(0.5, 1, 2, 5, 10, 15, 20, 30, 45, 60, 120),
            registry=self.registry,
        )
        self.tool_calls = Counter(
            "finops_tool_calls_total",
            "Tool calls through the gateway, by tool and outcome",
            ["tool", "outcome"],
            registry=self.registry,
        )
        self.model_calls = Counter(
            "finops_model_calls_total",
            "Model calls, by model and whether the reply passed its schema",
            ["model", "ok"],
            registry=self.registry,
        )
        self.model_tokens = Counter(
            "finops_model_tokens_total",
            "Model tokens, by model and direction",
            ["model", "direction"],
            registry=self.registry,
        )
        self.model_cost = Counter(
            "finops_model_cost_usd_total",
            "Estimated model spend in USD, for models with a configured price",
            ["model"],
            registry=self.registry,
        )
        self.data_months_behind = Gauge(
            "finops_data_months_behind",
            "How many months a source's published cost data is behind its deadline",
            ["provider"],
            registry=self.registry,
        )
        self.rate_limited = Counter(
            "finops_rate_limited_total",
            "Requests refused before any work, by reason",
            ["reason"],
            registry=self.registry,
        )

    def record_request(self, action: str, status: str, intent: str | None, seconds: float) -> None:
        self.requests.labels(action, status, intent or "none").inc()
        kind = "simple" if (intent or "out_of_scope") in SIMPLE_INTENTS else "multi_step"
        self.request_seconds.labels(kind).observe(seconds)

    def record_tool(self, tool: str, status: str, category: str) -> None:
        self.tool_calls.labels(tool, tool_outcome(status, category)).inc()

    def record_model(self, model: str, ok: bool, input_tokens: int, output_tokens: int) -> None:
        self.model_calls.labels(model, "true" if ok else "false").inc()
        self.model_tokens.labels(model, "input").inc(input_tokens)
        self.model_tokens.labels(model, "output").inc(output_tokens)
        price = self.prices.get(model)
        if price:
            self.model_cost.labels(model).inc(
                (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000
            )

    def exposition(self) -> bytes:
        return generate_latest(self.registry)


_lock = threading.Lock()
_metrics: Metrics | None = None


def metrics() -> Metrics:
    """The process-wide metrics (one registry per process, like the tracer)."""
    global _metrics
    with _lock:
        if _metrics is None:
            _metrics = Metrics()
        return _metrics


def reset_metrics(prices: dict[str, tuple[float, float]] | None = None) -> Metrics:
    """A fresh registry (tests)."""
    global _metrics
    with _lock:
        _metrics = Metrics(prices)
        return _metrics


def record_model_call(record: dict[str, Any]) -> None:
    metrics().record_model(
        str(record.get("model_id") or "unknown"),
        bool(record.get("ok")),
        int(record.get("input_tokens") or 0),
        int(record.get("output_tokens") or 0),
    )
