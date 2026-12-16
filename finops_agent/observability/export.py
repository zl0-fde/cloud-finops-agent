"""Sends traces to an OpenTelemetry collector, such as Phoenix.

    FINOPS_OTLP_ENDPOINT=http://phoenix:6006/v1/traces

Phoenix accepts OTLP over HTTP on its ``/v1/traces`` path, so nothing here is
specific to it: any OTLP/HTTP collector works. Export is off unless the
endpoint is set. Spans are batched on a background thread, so a slow or absent
collector never delays an answer; spans that cannot be delivered are dropped.

What is sent is exactly what the in-memory exporter sees: identifiers, statuses,
counts and timings (see ``tracing.py``). Every span of a request carries its
``request_id``, so one id finds the whole request in the collector.

Besides the project's own attribute names, model and tool spans carry the
OpenInference names Phoenix reads (``openinference.span.kind``,
``llm.model_name``, ``llm.token_count.*``, ``tool.name``), so its token and
latency columns fill in without a mapping.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from typing import Any

from finops_agent.observability.tracing import provider

ENDPOINT_ENV = "FINOPS_OTLP_ENDPOINT"
HEADERS_ENV = "FINOPS_OTLP_HEADERS"

_lock = threading.Lock()
_processors: dict[str, Any] = {}


def _headers(raw: str | None) -> dict[str, str]:
    """``name=value,name=value`` (for a collector that needs an API key header)."""
    headers: dict[str, str] = {}
    for pair in (raw or "").split(","):
        name, separator, value = pair.partition("=")
        if separator and name.strip():
            headers[name.strip()] = value.strip()
    return headers


def configure_otlp_export(endpoint: str, headers: Mapping[str, str] | None = None) -> Any:
    """Start exporting to ``endpoint``. Calling it again for the same endpoint does nothing."""
    with _lock:
        if endpoint in _processors:
            return _processors[endpoint]
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError as exc:  # pragma: no cover - depends on the installed extras
            raise RuntimeError(
                'Trace export is not installed. Run: pip install -e ".[otlp]"'
            ) from exc
        processor = BatchSpanProcessor(
            OTLPSpanExporter(endpoint=endpoint, headers=dict(headers or {}), timeout=10)
        )
        provider().add_span_processor(processor)
        _processors[endpoint] = processor
        return processor


def configure_export_from_env(env: Mapping[str, str] | None = None) -> str | None:
    """Turn export on if FINOPS_OTLP_ENDPOINT is set. Returns the endpoint in use."""
    env = os.environ if env is None else env
    endpoint = (env.get(ENDPOINT_ENV) or "").strip()
    if not endpoint:
        return None
    configure_otlp_export(endpoint, _headers(env.get(HEADERS_ENV)))
    return endpoint


def flush(timeout_millis: int = 5000) -> bool:
    """Send what is buffered now (at shutdown, and in tests)."""
    return bool(provider().force_flush(timeout_millis))
