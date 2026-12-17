"""Readiness, metrics, request ids, size limits and logs: what an operator relies on."""

import json
import logging

import pytest
from fastapi.testclient import TestClient

from finops_agent.api.serve import create_served_app
from finops_agent.observability.logs import JsonFormatter
from finops_agent.observability.metrics import Metrics, reset_metrics, tool_outcome

JULY = "How much did PRJ-0102 spend in July 2025?"


@pytest.fixture
def served(gold_path, tmp_path):
    reset_metrics({"scripted-haiku": (1.0, 5.0)})
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
    }
    with TestClient(create_served_app(env)) as client:
        token = client.post("/demo/login", json={"user_id": "omar.lim"}).json()["access_token"]
        yield client, {"Authorization": f"Bearer {token}"}


def sample(text: str, name: str, **labels: str) -> float:
    total = 0.0
    for line in text.splitlines():
        if line.startswith(name + "{") or line.startswith(name + " "):
            if all(f'{key}="{value}"' in line for key, value in labels.items()):
                total += float(line.rsplit(" ", 1)[1])
    return total


def test_readiness_reports_each_dependency_and_fails_when_one_is_down(served):
    client, _ = served
    body = client.get("/readyz").json()
    assert body["status"] == "ready"
    assert body["checks"] == {
        "database": True,
        "checkpoints": True,
        "memory": True,
        "cost_data": True,
        "document_index": True,
    }
    runtime = client.app.state.runtime
    runtime.store.engine.dispose()
    runtime.store.engine.connect = lambda: (_ for _ in ()).throw(OSError("db down"))
    down = client.get("/readyz")
    assert down.status_code == 503 and down.json()["checks"]["database"] is False
    assert "db down" not in down.text  # the reason stays in the logs, not the response
    assert client.get("/healthz").status_code == 200  # alive, just not ready


def test_metrics_count_requests_tools_models_and_cost(served):
    client, auth = served
    assert client.post("/v1/questions", json={"question": JULY}, headers=auth).status_code == 200
    text = client.get("/metrics").text
    assert sample(text, "finops_requests_total", status="completed", intent="simple_lookup") == 1
    assert sample(text, "finops_request_seconds_count", kind="simple") == 1
    assert sample(text, "finops_tool_calls_total", tool="query_cost", outcome="result") == 1
    assert sample(text, "finops_tool_calls_total", outcome="failed") == 0
    assert sample(text, "finops_model_calls_total", model="scripted-haiku", ok="true") >= 1
    tokens_in = sample(text, "finops_model_tokens_total", model="scripted-haiku", direction="input")
    tokens_out = sample(
        text, "finops_model_tokens_total", model="scripted-haiku", direction="output"
    )
    cost = sample(text, "finops_model_cost_usd_total", model="scripted-haiku")
    assert cost == pytest.approx((tokens_in * 1.0 + tokens_out * 5.0) / 1_000_000)
    # A model without a configured price has no cost line: nothing is guessed.
    assert sample(text, "finops_model_cost_usd_total", model="scripted-sonnet") == 0
    assert "omar.lim" not in text and "PRJ-0102" not in text


def test_tool_outcomes_separate_failures_from_refusals():
    assert tool_outcome("ok", "result") == "result"
    assert tool_outcome("no_data", "result") == "result"
    assert tool_outcome("denied", "stop") == "denied"
    assert tool_outcome("invalid_request", "correct") == "invalid"
    assert tool_outcome("timeout", "retryable") == "failed"
    assert tool_outcome("error", "stop") == "failed"
    assert Metrics(prices={}).prices == {}


def test_request_ids_are_returned_and_a_bad_one_is_replaced(served):
    client, _ = served
    given = client.get("/healthz", headers={"X-Request-ID": "lb-1234"})
    assert given.headers["x-request-id"] == "lb-1234"
    made = client.get("/healthz", headers={"X-Request-ID": "bad id\nwith newline"})
    assert made.headers["x-request-id"] != "bad id\nwith newline"
    assert len(made.headers["x-request-id"]) == 32
    assert made.headers["x-content-type-options"] == "nosniff"


def test_an_oversized_body_is_refused_before_it_is_read(served):
    client, auth = served
    big = client.post(
        "/v1/questions",
        content=json.dumps({"question": "x" * 70_000}),
        headers={**auth, "content-type": "application/json"},
    )
    assert big.status_code == 413


def test_logs_are_json_with_ids_and_never_the_question_or_the_answer(served, caplog):
    client, auth = served
    caplog.set_level(logging.INFO)
    caplog.set_level(logging.INFO, logger="finops_agent")  # as configure_logging does
    answer = client.post(
        "/v1/questions", json={"question": JULY}, headers={**auth, "X-Request-ID": "trace-me-1"}
    ).json()
    lines = [JsonFormatter().format(record) for record in caplog.records]
    finished = [json.loads(line) for line in lines if '"request finished"' in line]
    http = [json.loads(line) for line in lines if '"http request"' in line]
    assert finished and finished[-1]["request_id"] == answer["request_id"]
    assert finished[-1]["status"] == "completed" and finished[-1]["http_request_id"] == "trace-me-1"
    assert http[-1]["path"] == "/v1/questions" and http[-1]["status"] == 200
    everything = "\n".join(lines)
    assert JULY not in everything and "84,000" not in everything
    assert auth["Authorization"].split()[1] not in everything


def test_request_lines_are_quiet_until_the_server_configures_logging():
    from finops_agent.observability.logs import configure_logging

    app_logger = logging.getLogger("finops_agent")
    before = app_logger.level
    try:
        app_logger.setLevel(logging.WARNING)  # the import-time default
        assert not logging.getLogger("finops_agent.requests").isEnabledFor(logging.INFO)
        configure_logging("json", "INFO")
        assert logging.getLogger("finops_agent.requests").isEnabledFor(logging.INFO)
    finally:
        app_logger.setLevel(before)
