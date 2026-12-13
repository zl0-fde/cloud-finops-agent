"""The production adapters, against fake clients. No AWS call is made."""

import io
import json
from decimal import Decimal

import numpy as np
import pytest

from finops_agent.agents.bedrock import BedrockReasoner, ModelCallFailed
from finops_agent.agents.reasoner import ModelRouter, Triage, structured_call
from finops_agent.agents.scripted import ScriptedReasoner
from finops_agent.query_service.athena import AthenaExecutor
from finops_agent.query_service.executor import QueryFailed, QueryTimeout
from finops_agent.retrieval_service.bedrock_embedder import BedrockCohereEmbedder, EmbeddingFailed

# ---------------------------------------------------------------- Athena


class FakeAthena:
    def __init__(self, states=("RUNNING", "SUCCEEDED"), pages=None):
        self.states = list(states)
        self.pages = pages or []
        self.started = []
        self.stopped = []

    def start_query_execution(self, **request):
        self.started.append(request)
        return {"QueryExecutionId": "athena-q-1"}

    def get_query_execution(self, QueryExecutionId):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"QueryExecution": {"Status": {"State": state}}}

    def stop_query_execution(self, QueryExecutionId):
        self.stopped.append(QueryExecutionId)

    def get_query_results(self, **request):
        return self.pages.pop(0)


def page(rows, token=None, header=True):
    info = [{"Name": "currency", "Type": "varchar"}, {"Name": "total", "Type": "decimal(18,2)"}]
    data = [{"Data": [{"VarCharValue": "currency"}, {"VarCharValue": "total"}]}] if header else []
    data += [{"Data": [{"VarCharValue": c}, {"VarCharValue": t}]} for c, t in rows]
    result = {"ResultSet": {"ResultSetMetadata": {"ColumnInfo": info}, "Rows": data}}
    if token:
        result["NextToken"] = token
    return result


SQL = (
    "SELECT currency, SUM(effective_cost) AS total FROM gold.agg_daily_cost "
    "WHERE project_id = ? AND billing_period = ? GROUP BY currency"
)


def test_athena_binds_values_as_parameters_and_keeps_money_exact():
    fake = FakeAthena(
        pages=[page([("SGD", "84000.10")], token="next"), page([("USD", "1.05")], header=False)]
    )
    executor = AthenaExecutor(
        fake, workgroup="finops-readonly", database="gold", sleep=lambda _: None
    )
    result = executor.execute(SQL, ("PRJ-0102", "2025-07"), timeout_seconds=30)
    request = fake.started[0]
    assert request["WorkGroup"] == "finops-readonly"
    assert request["ExecutionParameters"] == ["'PRJ-0102'", "'2025-07'"]
    assert "PRJ-0102" not in request["QueryString"]
    assert result.rows == [
        {"currency": "SGD", "total": Decimal("84000.10")},
        {"currency": "USD", "total": Decimal("1.05")},
    ]
    assert (result.query_id, result.engine) == ("athena-q-1", "athena")


def test_athena_quotes_parameters_and_rejects_control_characters():
    fake = FakeAthena(pages=[page([])])
    executor = AthenaExecutor(fake, workgroup="wg", database="gold", sleep=lambda _: None)
    executor.execute(SQL, ("O'Brien", "2025-07"), timeout_seconds=30)
    assert fake.started[0]["ExecutionParameters"][0] == "'O''Brien'"
    with pytest.raises(QueryFailed):
        executor.execute(SQL, ("PRJ\n-0102", "2025-07"), timeout_seconds=30)


def test_athena_cancels_a_query_that_runs_past_the_timeout():
    ticks = iter(range(100))
    fake = FakeAthena(states=("RUNNING",))
    executor = AthenaExecutor(
        fake, workgroup="wg", database="gold", sleep=lambda _: None, clock=lambda: next(ticks)
    )
    with pytest.raises(QueryTimeout):
        executor.execute(SQL, ("PRJ-0102", "2025-07"), timeout_seconds=3)
    assert fake.stopped == ["athena-q-1"]


def test_athena_failures_carry_no_query_text():
    executor = AthenaExecutor(FakeAthena(states=("FAILED",)), workgroup="wg", database="gold")
    with pytest.raises(QueryFailed) as error:
        executor.execute(SQL, ("PRJ-0102", "2025-07"), timeout_seconds=30)
    assert "SELECT" not in str(error.value)
    with pytest.raises(ValueError):
        AthenaExecutor(FakeAthena(), workgroup="wg; drop", database="gold")


# ---------------------------------------------------------------- Bedrock


class FakeBedrock:
    def __init__(self, text='{"intent": "simple_lookup"}', stop="end_turn", tool=False, error=None):
        self.text, self.stop, self.tool, self.error = text, stop, tool, error
        self.requests = []

    def converse(self, **request):
        self.requests.append(request)
        if self.error:
            raise self.error
        content = [{"toolUse": {"name": "run_sql"}}] if self.tool else [{"text": self.text}]
        return {
            "stopReason": self.stop,
            "output": {"message": {"content": content}},
            "usage": {"inputTokens": 120, "outputTokens": 9},
        }


def test_bedrock_sends_the_task_prompt_and_reports_usage():
    fake = FakeBedrock()
    reply = BedrockReasoner(fake, "apac.anthropic.claude-haiku").complete(
        "triage", {"question": "q"}
    )
    request = fake.requests[0]
    assert "You classify one question" in request["system"][0]["text"]
    assert request["inferenceConfig"]["temperature"] == 0.0
    assert json.loads(request["messages"][0]["content"][0]["text"]) == {"question": "q"}
    assert (reply.input_tokens, reply.output_tokens) == (120, 9)


@pytest.mark.parametrize(
    "fake",
    [
        FakeBedrock(stop="max_tokens"),
        FakeBedrock(tool=True),
        FakeBedrock(error=ConnectionError("secret endpoint detail")),
    ],
)
def test_bedrock_unusable_replies_raise_without_details(fake):
    with pytest.raises(ModelCallFailed) as error:
        BedrockReasoner(fake, "model").complete("triage", {"question": "q"})
    assert "secret endpoint detail" not in str(error.value)


def test_a_failed_bedrock_call_falls_back_like_an_invalid_reply():
    router = ModelRouter(
        {
            "haiku": BedrockReasoner(FakeBedrock(stop="max_tokens"), "small"),
            "sonnet": ScriptedReasoner("large"),
        }
    )
    parsed, calls = structured_call(
        router,
        "triage",
        "triage",
        {"question": "How much did PRJ-0102 spend in July 2025?"},
        Triage,
        fallback_node="escalation",
    )
    assert parsed is not None
    assert [(call["role"], call["ok"]) for call in calls] == [("haiku", False), ("sonnet", True)]


# ---------------------------------------------------------------- embeddings


class FakeEmbed:
    def __init__(self, dimensions=4):
        self.dimensions = dimensions
        self.requests = []

    def invoke_model(self, **request):
        body = json.loads(request["body"])
        self.requests.append(body)
        vectors = [[float(len(text)), 1.0, 0.0, 0.0][: self.dimensions] for text in body["texts"]]
        return {"body": io.BytesIO(json.dumps({"embeddings": vectors}).encode())}


def test_cohere_embedder_uses_the_right_input_types_and_batches():
    fake = FakeEmbed()
    embedder = BedrockCohereEmbedder(fake, dimensions=4)
    documents = embedder.embed_documents([f"passage {n}" for n in range(100)])
    query = embedder.embed_query("approval")
    assert [request["input_type"] for request in fake.requests] == [
        "search_document",
        "search_document",
        "search_query",
    ]
    assert [len(request["texts"]) for request in fake.requests[:2]] == [96, 4]
    assert documents.shape == (100, 4)
    assert np.allclose(np.linalg.norm(documents, axis=1), 1.0)
    assert np.isclose(np.linalg.norm(query), 1.0)


def test_cohere_embedder_rejects_a_wrong_dimension():
    with pytest.raises(EmbeddingFailed):
        BedrockCohereEmbedder(FakeEmbed(dimensions=3), dimensions=4).embed_query("x")
