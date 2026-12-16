"""OpenTelemetry setup and the span helpers the rest of the code uses.

Attributes never carry the access token, the question text or the answer text:
only identifiers, statuses, counts and timings. The one exception is a switch
for demos, ``FINOPS_TRACE_CONTENT=1``, which adds the redacted question and the
answer to the request span; it is off unless set.

Finished spans are kept in memory so tests, the evals and the local runtime can
read a trace back. The buffer is bounded (``FINOPS_TRACE_BUFFER`` spans, 5000 by
default, 0 to keep none): a service that runs for weeks must not grow with every
request. Sending spans to a collector such as Phoenix is in ``export.py``.
"""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Span, Status, StatusCode

TRACER_NAME = "finops_agent"
SERVICE_NAME = "finops-agent"

BUFFER_ENV = "FINOPS_TRACE_BUFFER"
CONTENT_ENV = "FINOPS_TRACE_CONTENT"
DEFAULT_BUFFER = 5000

_lock = threading.Lock()
_exporter: BoundedSpanExporter | None = None
_provider: TracerProvider | None = None


class BoundedSpanExporter(SpanExporter):
    """Keeps the most recent ``max_spans`` finished spans and drops older ones."""

    def __init__(self, max_spans: int = DEFAULT_BUFFER) -> None:
        self.max_spans = max(0, int(max_spans))
        self._spans: deque[ReadableSpan] = deque(maxlen=self.max_spans or 1)
        self._guard = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        if self.max_spans:
            with self._guard:
                self._spans.extend(spans)
        return SpanExportResult.SUCCESS

    def get_finished_spans(self) -> tuple[ReadableSpan, ...]:
        with self._guard:
            return tuple(self._spans)

    def clear(self) -> None:
        with self._guard:
            self._spans.clear()

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def _buffer_size() -> int:
    raw = (os.environ.get(BUFFER_ENV) or "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_BUFFER
    except ValueError:
        return DEFAULT_BUFFER


def content_enabled() -> bool:
    """Whether the question and the answer may be put on the request span (demos only)."""
    return (os.environ.get(CONTENT_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def setup_local_tracing() -> BoundedSpanExporter:
    """Install a tracer provider that keeps recent finished spans in memory. Idempotent.

    OpenTelemetry allows one global provider per process, so this provider is
    created once and shared; spans are told apart by trace id.
    """
    global _exporter, _provider
    with _lock:
        if _exporter is None:
            from opentelemetry.sdk.resources import Resource

            _exporter = BoundedSpanExporter(_buffer_size())
            _provider = TracerProvider(resource=Resource.create({"service.name": SERVICE_NAME}))
            _provider.add_span_processor(SimpleSpanProcessor(_exporter))
            trace.set_tracer_provider(_provider)
        return _exporter


def provider() -> TracerProvider:
    """The shared tracer provider, created on first use."""
    setup_local_tracing()
    assert _provider is not None
    return _provider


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
