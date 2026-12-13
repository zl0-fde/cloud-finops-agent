"""AnthropicReasoner and the model factory, with fake clients only (no network, no cost)."""

import json
from types import SimpleNamespace

import pytest

from finops_agent.agents.anthropic_api import FALLBACK_BETA, AnthropicReasoner, ModelCallFailed
from finops_agent.agents.bedrock import BedrockReasoner
from finops_agent.agents.factory import build_models
from finops_agent.agents.reasoner import ModelRouter, Triage, structured_call
from finops_agent.agents.scripted import ScriptedReasoner


class FakeMessages:
    def __init__(self, owner):
        self.owner = owner

    def create(self, **request):
        self.owner.requests.append(request)
        if self.owner.error:
            raise self.owner.error
        return self.owner.response


class FakeClaude:
    """Shaped like the SDK client: ``client.messages`` and ``client.beta.messages``."""

    def __init__(self, blocks=None, stop="end_turn", error=None, model=None, stop_details=None):
        if blocks is None:
            blocks = [{"type": "text", "text": '{"intent": "simple_lookup"}'}]
        self.response = SimpleNamespace(
            stop_reason=stop,
            stop_details=stop_details,
            content=[SimpleNamespace(**block) for block in blocks],
            model=model,
            usage=SimpleNamespace(input_tokens=410, output_tokens=60),
        )
        self.error = error
        self.requests = []
        self.messages = FakeMessages(self)
        self.beta = SimpleNamespace(messages=FakeMessages(self))


def test_sends_the_task_prompt_as_system_and_no_sampling_parameters():
    fake = FakeClaude()
    reply = AnthropicReasoner(fake, "claude-haiku-5-5").complete("triage", {"question": "q"})
    [request] = fake.requests
    assert request["model"] == "claude-haiku-5-5"
    assert "You classify one question" in request["system"]
    assert json.loads(request["messages"][0]["content"]) == {"question": "q"}
    assert request["output_config"] == {"effort": "low"}
    for name in ("temperature", "top_p", "top_k", "betas", "fallbacks"):
        assert name not in request
    assert reply.model_id == "claude-haiku-5-5"
    assert (reply.input_tokens, reply.output_tokens) == (410, 60)


def test_thinking_blocks_are_skipped_and_only_text_is_read():
    fake = FakeClaude(
        blocks=[
            {"type": "thinking", "thinking": ""},
            {"type": "text", "text": "Here it is:\n"},
            {"type": "text", "text": '{"intent": "policy_question"}'},
        ]
    )
    reply = AnthropicReasoner(fake, "m").complete("triage", {"question": "q"})
    assert reply.text == 'Here it is:\n{"intent": "policy_question"}'


def test_refusal_fallback_uses_the_beta_endpoint_and_reports_the_model_that_answered():
    fake = FakeClaude(model="claude-sonnet-5")
    reply = AnthropicReasoner(fake, "claude-sonnet-5-5", refusal_fallback=True).complete(
        "triage", {"question": "q"}
    )
    [request] = fake.requests
    assert request["betas"] == [FALLBACK_BETA] and request["fallbacks"] == "default"
    assert reply.model_id == "claude-sonnet-5"


@pytest.mark.parametrize(
    "fake",
    [
        FakeClaude(stop="max_tokens"),
        FakeClaude(stop="refusal", stop_details=SimpleNamespace(category="cyber")),
        FakeClaude(blocks=[{"type": "tool_use", "name": "run_sql", "input": {}}], stop="end_turn"),
        FakeClaude(error=ConnectionError("sk-ant-secret and endpoint detail")),
    ],
)
def test_unusable_replies_raise_without_details(fake):
    with pytest.raises(ModelCallFailed) as error:
        AnthropicReasoner(fake, "m").complete("triage", {"question": "q"})
    assert "secret" not in str(error.value) and "detail" not in str(error.value)


def test_bad_settings_and_unknown_tasks_are_rejected():
    with pytest.raises(ValueError):
        AnthropicReasoner(FakeClaude(), "m", effort="extreme")
    with pytest.raises(ValueError):
        AnthropicReasoner(FakeClaude(), "m", max_tokens=100)
    with pytest.raises(ModelCallFailed):
        AnthropicReasoner(FakeClaude(), "m").complete("no_such_task", {})


def test_a_failed_claude_call_falls_back_like_an_invalid_reply():
    router = ModelRouter(
        {
            "haiku": AnthropicReasoner(FakeClaude(stop="max_tokens"), "small"),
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


# ---------------------------------------------------------------- factory


def test_factory_defaults_to_the_scripted_models():
    models = build_models({})
    assert all(isinstance(model, ScriptedReasoner) for model in models.values())
    assert set(models) == {"haiku", "sonnet"}


def test_factory_builds_claude_roles_with_fallback_on_the_larger_model_only():
    fake = FakeClaude()
    models = build_models({"FINOPS_MODEL_PROVIDER": "anthropic"}, client=fake)
    assert models["sonnet"].model_id == "claude-sonnet-5-5"
    assert models["haiku"].model_id == "claude-haiku-5-5"
    models["haiku"].complete("triage", {"question": "q"})
    models["sonnet"].complete("triage", {"question": "q"})
    assert "betas" not in fake.requests[0] and fake.requests[1]["betas"] == [FALLBACK_BETA]


def test_factory_reads_model_ids_and_effort_from_the_environment():
    fake = FakeClaude()
    models = build_models(
        {
            "FINOPS_MODEL_PROVIDER": "anthropic",
            "FINOPS_SONNET_MODEL_ID": "claude-opus-5-5",
            "FINOPS_MODEL_EFFORT": "default",
            "FINOPS_REFUSAL_FALLBACK": "0",
        },
        client=fake,
    )
    assert models["sonnet"].model_id == "claude-opus-5-5"
    models["sonnet"].complete("triage", {"question": "q"})
    assert "output_config" not in fake.requests[0] and "betas" not in fake.requests[0]


def test_factory_bedrock_needs_explicit_model_ids():
    with pytest.raises(ValueError):
        build_models({"FINOPS_MODEL_PROVIDER": "bedrock"}, client=object())
    models = build_models(
        {
            "FINOPS_MODEL_PROVIDER": "bedrock",
            "FINOPS_SONNET_MODEL_ID": "us.anthropic.claude-sonnet-4-6",
            "FINOPS_HAIKU_MODEL_ID": "us.anthropic.claude-sonnet-4-6",
        },
        client=object(),
    )
    assert all(isinstance(model, BedrockReasoner) for model in models.values())


def test_factory_rejects_an_unknown_provider():
    with pytest.raises(ValueError):
        build_models({"FINOPS_MODEL_PROVIDER": "openai"})


def test_local_runtime_accepts_injected_models(gold_path):
    from finops_agent.runtime.local import build_local_runtime

    models = {
        "haiku": ScriptedReasoner("injected-haiku"),
        "sonnet": ScriptedReasoner("injected-sonnet"),
    }
    with build_local_runtime(gold_path, as_of="2026-06-22", models=models) as runtime:
        assert runtime.haiku is models["haiku"]
        assert runtime.service.versions()["models"] == {
            "haiku": "injected-haiku",
            "sonnet": "injected-sonnet",
        }
