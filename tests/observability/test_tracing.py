"""One trace per request: node, model and tool spans, usage and the version bundle."""

import pytest

from finops_agent.identity.seed import CLOUD_ENGINEER, PROJECT_OWNER
from finops_agent.observability.tracing import spans_for_trace
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import COST_BASIS, CRITICAL_RESOURCE

COMBINED = (
    f"Why did {CRITICAL_RESOURCE.project_name} cost go up last month and how can we optimize it?"
)


@pytest.fixture(scope="module")
def traced(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        token = runtime.token_for(CLOUD_ENGINEER)
        response = runtime.service.ask(token, COMBINED)
        yield runtime, token, response, spans_for_trace(response.trace_id)


def parent_name(span, spans):
    by_id = {item.context.span_id: item for item in spans}
    parent = by_id.get(span.parent.span_id) if span.parent else None
    return parent.name if parent else None


def test_every_node_model_call_and_tool_call_has_a_span_in_one_trace(traced):
    _, _, response, spans = traced
    names = [span.name for span in spans]
    assert names.count("finops.request") == 1
    nodes = [span.attributes["graph.node"] for span in spans if span.name.startswith("node.")]
    assert nodes[:3] == ["authenticate", "input_guardrail", "understand"]
    assert nodes[-1] == "audit"
    assert names.count("model.call") == len(response.model_calls)
    assert names.count("tool.call") == len(response.tool_calls)


def test_tool_spans_from_the_gateway_thread_hang_under_their_node(traced):
    _, _, _, spans = traced
    tools = [span for span in spans if span.name == "tool.call"]
    assert {parent_name(span, spans) for span in tools} == {"node.validate", "node.execute_tools"}
    models = [span for span in spans if span.name == "model.call"]
    assert all(parent_name(span, spans).startswith("node.") for span in models)
    root = next(span for span in spans if span.name == "finops.request")
    nodes = [span for span in spans if span.name.startswith("node.")]
    assert all(parent_name(span, spans) == "finops.request" for span in nodes)
    assert root.attributes["request.outcome"] == "answered"


def test_spans_carry_ids_roles_queries_and_documents_but_no_text_or_token(traced):
    _, token, response, spans = traced
    tools = {
        span.attributes["tool.name"]: span.attributes for span in spans if span.name == "tool.call"
    }
    assert tools["compare_periods"]["agent.role"] == "cost_analysis"
    assert tools["compare_periods"]["query_ids"]
    assert "POL-OPS-004" in tools["search_documents"]["document_ids"]
    assert tools["search_documents"]["index_version"].startswith("finops-kb-")
    assert all(attributes["request_id"] == response.request_id for attributes in tools.values())
    model = next(span.attributes for span in spans if span.name == "model.call")
    assert {"model.role", "model.id", "model.input_tokens", "model.ok"} <= set(model)
    everything = str([dict(span.attributes) for span in spans])
    assert token not in everything
    assert COMBINED not in everything and response.answer[:60] not in everything


def test_parallel_tool_calls_overlap_in_time(traced):
    _, _, _, spans = traced
    pair = [
        span
        for span in spans
        if span.name == "tool.call"
        and span.attributes["tool.name"] in ("project_context", "commitment_coverage")
    ]
    first, second = sorted(pair, key=lambda span: span.start_time)
    assert second.start_time < first.end_time


def test_usage_is_summed_per_step(traced):
    _, _, response, _ = traced
    usage = response.usage
    assert usage["model_calls"] == len(response.model_calls)
    assert usage["tool_calls"] == len(response.tool_calls)
    assert usage["model"]["supervisor"]["calls"] == 4
    assert usage["input_tokens"] == sum(item["input_tokens"] for item in usage["model"].values())
    assert set(usage["tools"]) == {"intake", "cost_analysis", "optimization", "policy"}


def test_each_request_records_the_version_bundle(traced):
    runtime, token, response, spans = traced
    versions = response.versions
    assert {
        "prompt_version",
        "models",
        "catalog_version",
        "index_version",
        "embedding_model",
        "rules_version",
    } <= set(versions)
    assert versions["bundle_id"].startswith("vb-")
    root = next(span for span in spans if span.name == "finops.request")
    assert root.attributes["versions.bundle_id"] == versions["bundle_id"]
    stored = runtime.service.task(token, response.request_id)["versions"]
    assert stored["bundle_id"] == versions["bundle_id"]


def test_a_paused_request_is_not_an_error_and_resumes_in_its_own_trace(gold_path):
    with build_local_runtime(gold_path, as_of=COST_BASIS.as_of) as runtime:
        token = runtime.token_for(PROJECT_OWNER)
        waiting = runtime.service.ask(token, "How much did PRJ-0102 cost?")
        spans = spans_for_trace(waiting.trace_id)
        clarify = next(span for span in spans if span.name == "node.clarify")
        assert clarify.attributes["graph.interrupted"] is True
        assert clarify.status.is_ok
        resumed = runtime.service.reply(token, waiting.thread_id, "July 2025")
    assert resumed.trace_id and resumed.trace_id != waiting.trace_id
    assert resumed.outcome == "answered"
