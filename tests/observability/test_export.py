"""Sending traces to a collector, the bounded in-memory buffer, and the content switch."""

import gzip
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from finops_agent.identity.seed import CLOUD_ENGINEER, PROJECT_OWNER
from finops_agent.observability import export, tracing
from finops_agent.observability.tracing import BoundedSpanExporter, spans_for_trace
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import COST_BASIS, ENDING_PROJECT

JULY = f"How much did {COST_BASIS.project_id} spend in July 2025?"


class Collector:
    """A minimal OTLP/HTTP collector on a loopback port: it keeps what it is sent."""

    def __init__(self) -> None:
        self.spans: list[dict] = []
        self.paths: list[str] = []
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the name the base class calls
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                request = ExportTraceServiceRequest()
                request.ParseFromString(body)
                collector.paths.append(self.path)
                for resource in request.resource_spans:
                    service = {a.key: a.value.string_value for a in resource.resource.attributes}
                    for scope in resource.scope_spans:
                        for span in scope.spans:
                            collector.spans.append(
                                {
                                    "name": span.name,
                                    "trace_id": span.trace_id.hex(),
                                    "service": service.get("service.name"),
                                    "attributes": {
                                        a.key: a.value.string_value
                                        or a.value.int_value
                                        or a.value.bool_value
                                        for a in span.attributes
                                    },
                                }
                            )
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}/v1/traces"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def collector():
    server = Collector()
    yield server
    server.close()
    # Stop exporting to the closed collector, so later tests do not retry against it.
    for endpoint, processor in list(export._processors.items()):
        if endpoint == server.endpoint:
            processor.shutdown()
            del export._processors[endpoint]


def test_export_is_off_unless_an_endpoint_is_set():
    assert export.configure_export_from_env({}) is None
    assert export.configure_export_from_env({"FINOPS_OTLP_ENDPOINT": "  "}) is None
    assert export._headers("api_key=abc, x-team = finops,broken") == {
        "api_key": "abc",
        "x-team": "finops",
    }


def test_one_request_id_finds_the_whole_request_in_the_collector(gold_path, collector):
    assert export.configure_export_from_env({"FINOPS_OTLP_ENDPOINT": collector.endpoint})
    export.configure_otlp_export(collector.endpoint)  # again: still one exporter
    assert list(export._processors).count(collector.endpoint) == 1

    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        token = runtime.token_for(CLOUD_ENGINEER)
        response = runtime.service.ask(
            token, f"How can we save money on {ENDING_PROJECT.project_id}?"
        )
        other = runtime.service.ask(runtime.token_for(PROJECT_OWNER), JULY)
    assert export.flush()

    assert set(collector.paths) == {"/v1/traces"}
    mine = [s for s in collector.spans if s["attributes"].get("request_id") == response.request_id]
    names = {span["name"] for span in mine}
    # The request, the graph nodes up to the pause for review, and every tool call.
    assert {"finops.request", "node.authenticate", "node.execute_tools", "node.proposal"} <= names
    assert "tool.call" in names
    assert {span["service"] for span in mine} == {"finops-agent"}
    assert {span["trace_id"] for span in mine} == {response.trace_id}
    # Model calls are children in the same trace and carry tokens for the collector's columns.
    in_trace = [s for s in collector.spans if s["trace_id"] == response.trace_id]
    models = [s for s in in_trace if s["name"] == "model.call"]
    assert models and all(
        s["attributes"]["openinference.span.kind"] == "LLM"
        and s["attributes"]["llm.model_name"].startswith("scripted-")
        and "llm.token_count.prompt" in s["attributes"]
        for s in models
    )
    tools = [s for s in mine if s["name"] == "tool.call"]
    assert {s["attributes"]["openinference.span.kind"] for s in tools} == {"TOOL"}
    assert len(tools) == len(response.tool_calls)
    # The other user's request is a different trace and none of it is under this id.
    assert other.request_id not in {s["attributes"].get("request_id") for s in mine}
    # Nothing sensitive left the process: no token, no question, no answer text.
    sent = str(collector.spans)
    assert token not in sent and "save money" not in sent and response.answer[:40] not in sent


def test_the_content_switch_adds_question_and_answer_only_when_set(gold_path, monkeypatch):
    with build_local_runtime(gold_path, as_of=COST_BASIS.as_of) as runtime:
        token = runtime.token_for(PROJECT_OWNER)
        plain = runtime.service.ask(token, JULY)
        monkeypatch.setenv("FINOPS_TRACE_CONTENT", "1")
        shown = runtime.service.ask(token, JULY + " My key is AKIAABCDEFGHIJKLMNOP")

    def root(response):
        return next(s for s in spans_for_trace(response.trace_id) if s.name == "finops.request")

    assert "input.value" not in root(plain).attributes
    assert "output.value" not in root(plain).attributes
    attributes = root(shown).attributes
    assert attributes["input.value"].startswith(JULY)
    assert "AKIA" not in attributes["input.value"]  # still the redacted question
    assert "SGD 84,000.00" in attributes["output.value"]
    assert token not in str(dict(attributes))


def test_the_in_memory_buffer_keeps_only_the_most_recent_spans(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    exporter = BoundedSpanExporter(max_spans=3)
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    for index in range(10):
        with tracer.start_as_current_span(f"span-{index}"):
            pass
    assert [span.name for span in exporter.get_finished_spans()] == ["span-7", "span-8", "span-9"]

    off = BoundedSpanExporter(max_spans=0)
    provider.add_span_processor(SimpleSpanProcessor(off))
    with tracer.start_as_current_span("dropped"):
        pass
    assert off.get_finished_spans() == ()

    monkeypatch.setenv("FINOPS_TRACE_BUFFER", "250")
    assert tracing._buffer_size() == 250
    monkeypatch.setenv("FINOPS_TRACE_BUFFER", "not-a-number")
    assert tracing._buffer_size() == tracing.DEFAULT_BUFFER
