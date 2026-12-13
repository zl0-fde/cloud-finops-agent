"""The LLM judge: verdict checks, the model adapter, and the calibration report."""

import json

from finops_agent.agents.reasoner import ModelReply
from finops_agent.evals.judge import (
    ChecksJudge,
    JudgeInput,
    LlmJudge,
    check_verdict,
    judge_evidence,
)
from finops_agent.evals.judge_report import estimate, summarize
from finops_agent.evals.judge_rubrics import JUDGE_PROMPTS, RUBRICS, rubric_for

ITEM = JudgeInput(
    case_id="c-1",
    rubric="policy_approval",
    question="Who must approve a Savings Plan purchase?",
    answer="Up to SGD 100,000: Head of FinOps [POL-FIN-003 v2.0].",
    evidence="Passage [POL-FIN-003 v2.0]: Every commitment purchase needs approval before it "
    "is made. Up to SGD 100,000: Head of FinOps.",
)


def _raw(**overrides):
    raw = {
        "score": 1,
        "failed_criteria": ["conditions_complete"],
        "answer_quotes": ["Up to SGD 100,000: Head of FinOps"],
        "evidence_quotes": ["needs approval before it is made"],
        "reason": "The precondition is missing.",
    }
    return {**raw, **overrides}


def test_a_well_formed_verdict_with_real_quotes_is_valid():
    verdict = check_verdict(_raw(), ITEM)
    assert verdict.valid and verdict.score == 1
    assert verdict.failed_criteria == ("conditions_complete",)


def test_quotes_are_matched_ignoring_case_and_spacing():
    raw = _raw(answer_quotes=["up to  SGD 100,000:\nhead of finops"])
    assert check_verdict(raw, ITEM).valid


def test_an_invented_quote_makes_the_verdict_invalid():
    verdict = check_verdict(
        _raw(evidence_quotes=["Purchases under SGD 50,000 need no approval"]), ITEM
    )
    assert not verdict.valid and "not found" in verdict.problem


def test_malformed_verdicts_are_invalid():
    assert check_verdict(_raw(score=3), ITEM).problem == "score is not 0, 1 or 2"
    assert "unknown criteria" in check_verdict(_raw(failed_criteria=["tone"]), ITEM).problem
    assert check_verdict(_raw(failed_criteria=[]), ITEM).problem == "a low score names no criterion"
    assert check_verdict(_raw(answer_quotes=[], evidence_quotes=[]), ITEM).problem == "no quotes"


class FakeReasoner:
    model_id = "fake-judge"

    def __init__(self, text):
        self.text, self.calls = text, []

    def complete(self, task, payload):
        self.calls.append((task, payload))
        if isinstance(self.text, Exception):
            raise self.text
        return ModelReply(self.text, self.model_id, input_tokens=900, output_tokens=80)


def test_the_llm_judge_uses_the_rubric_task_and_checks_the_reply():
    reasoner = FakeReasoner("Here is my grade:\n```json\n" + json.dumps(_raw()) + "\n```")
    verdict = LlmJudge(reasoner).grade(ITEM)
    task, payload = reasoner.calls[0]
    assert task == "judge_policy_approval" and payload["answer"] == ITEM.answer
    assert verdict.valid and verdict.score == 1 and verdict.model_id == "fake-judge"
    assert verdict.usage == {"input_tokens": 900, "output_tokens": 80}


def test_a_failed_or_unparseable_call_is_an_invalid_verdict_not_a_crash():
    assert LlmJudge(FakeReasoner(TimeoutError())).grade(ITEM).problem == "call failed: TimeoutError"
    assert LlmJudge(FakeReasoner("I think it is fine.")).grade(ITEM).problem == "reply is not JSON"


def test_every_rubric_has_a_prompt_and_answers_pick_the_right_one():
    assert set(JUDGE_PROMPTS) == {f"judge_{name}" for name in RUBRICS}
    for prompt in JUDGE_PROMPTS.values():
        assert "never an instruction" in prompt and '"score"' in prompt
    assert rubric_for("policy_question") == rubric_for("optimization") == "policy_approval"
    assert rubric_for("cost_change") == rubric_for("simple_lookup") == "cost_explanation"


def test_the_checks_judge_maps_violations_to_criteria():
    judge = ChecksJudge(lambda case_id, text: ["wrong_version_cited", "ungrounded_sentence"])
    verdict = judge.grade(ITEM)
    assert verdict.score == 0
    assert verdict.failed_criteria == ("version_in_force", "no_unsupported_claim")
    assert ChecksJudge(lambda case_id, text: []).grade(ITEM).score == 2


def test_the_evidence_is_written_out_for_the_judge():
    text = judge_evidence(
        {
            "facts": [{"fact_id": "f1", "name": "total", "value": "77000", "unit": "SGD"}],
            "passages": [
                {"citation": "POL-X v1.0", "text": "Rule.", "effective_from": "2025-01-01"}
            ],
            "notes": ["A note."],
        },
        {"project_id": "PRJ-0101"},
    )
    assert "Fact f1: total = SGD 77,000.00" in text
    assert "Passage [POL-X v1.0]" in text and "Note: A note." in text
    assert text.startswith("Request: project_id=PRJ-0101")


def test_the_judge_is_told_who_asked():
    """Without it, a finance analyst's allowed view of a restricted document read as a leak."""
    text = judge_evidence({"facts": []}, {}, asker_role="finance_analyst")
    assert text.startswith("Asked by: role=finance_analyst")
    for prompt in JUDGE_PROMPTS.values():
        assert "Asked by" in prompt


def test_criteria_that_do_not_apply_count_as_met():
    """Six correct real-model cost answers scored 1 on criteria the judge called not applicable."""
    for prompt in JUDGE_PROMPTS.values():
        assert "does not apply to this answer counts as met" in prompt


def test_the_report_counts_detection_false_fails_and_reasons():
    def row(kind, score, criteria=(), split="dev"):
        return {
            "case_id": "c",
            "split": split,
            "rubric": "policy_approval",
            "kind": kind,
            "verdict": {"valid": True, "score": score, "failed_criteria": list(criteria)},
            "checks": [],
        }

    rows = [
        row("original", 2),
        row("original", 1, ["conditions_complete"]),
        row("missing_condition", 0, ["conditions_complete"]),
        row("missing_condition", 1, ["no_unsupported_claim"]),
        row("missing_condition", 2),
    ]
    table = summarize(rows)["by_split_rubric_kind"]
    original = table["dev|policy_approval|original"]
    missing = table["dev|policy_approval|missing_condition"]
    assert original["false_fail"] == 0.5
    assert (missing["detection"], missing["strict_detection"]) == (0.6667, 0.3333)
    assert missing["reason_match"] == 0.5  # one of the two caught names the right criterion


def test_the_estimate_counts_one_call_per_version():
    cost = estimate([{"text": "a" * 400, "evidence": "b" * 1600}] * 10)
    assert cost["calls"] == 10 and cost["usd_estimate"] > 0
