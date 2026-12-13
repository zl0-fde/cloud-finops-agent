"""OpenTelemetry setup and the span helpers the rest of the code uses.

Attributes never carry the access token, the question text or the answer text:
only identifiers, statuses, counts and timings.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Span, Status, StatusCode

TRACER_NAME = "finops_agent"
SERVICE_NAME = "finops-agent"

_lock = threading.Lock()
_exporter: InMemorySpanExporter | None = None
_provider: TracerProvider | None = None


def setup_local_tracing() -> InMemorySpanExporter:
    """Install a tracer provider that keeps finished spans in memory. Idempotent.

    OpenTelemetry allows one global provider per process, so this provider is
    created once and shared; spans are told apart by trace id.
    """
    global _exporter, _provider
    with _lock:
        if _exporter is None:
            from opentelemetry.sdk.resources import Resource

            _exporter = InMemorySpanExporter()
            _provider = TracerProvider(resource=Resource.create({"service.name": SERVICE_NAME}))
            _provider.add_span_processor(SimpleSpanProcessor(_exporter))
            trace.set_tracer_provider(_provider)
        return _exporter


def tracer() -> trace.Tracer:
    if _provider is not None:
        return _provider.get_tracer(TRACER_NAME)
    return trace.get_tracer(TRACER_NAME)


def _value(value: Any) -> Any:
    """OpenTelemetry accepts scalars and lists of scalars."""
    if isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list | tuple) and all(isinstance(item, str) for item in value):
        return list(value)
    return json.dumps(value, sort_keys=True, default=str)


def set_attributes(span: Span, attributes: Mapping[str, Any]) -> None:
    for key, value in attributes.items():
        if value is not None:
            span.set_attribute(key, _value(value))


@contextmanager
def start_span(
    name: str, attributes: Mapping[str, Any] | None = None, parent: Any = None
) -> Iterator[Span]:
    """A span as the current span. ``parent`` is a context captured in another thread.

    Exceptions are recorded by type only; their messages can contain data.
    A graph pause (interrupt) is not an error.
    """
    with tracer().start_as_current_span(
        name, context=parent, record_exception=False, set_status_on_exception=False
    ) as span:
        set_attributes(span, attributes or {})
        try:
            yield span
        except Exception as exc:
            if type(exc).__name__ in ("GraphInterrupt", "NodeInterrupt"):
                span.set_attribute("graph.interrupted", True)
            else:
                span.set_attribute("error.type", type(exc).__name__)
                mark_error(span, type(exc).__name__)
            raise


def capture_context() -> Any:
    """The current trace context, to parent spans created on another thread."""
    return otel_context.get_current()


def mark_error(span: Span, description: str) -> None:
    span.set_status(Status(StatusCode.ERROR, description))


def current_trace_id() -> str:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else ""


def spans_for_trace(trace_id: str) -> list[ReadableSpan]:
    """Finished spans of one trace, oldest first (local exporter only)."""
    if _exporter is None or not trace_id:
        return []
    return sorted(
        (
            span
            for span in _exporter.get_finished_spans()
            if format(span.context.trace_id, "032x") == trace_id
        ),
        key=lambda span: span.start_time or 0,
    )
