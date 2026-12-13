"""Collecting answers for calibration: the billed path, run here with scripted models."""

import argparse

import pytest

from finops_agent.evals.answers import (
    add_answer_options,
    collect_answers,
    estimate_live_cost,
    load_answers,
    model_written,
    obtain_answers,
    save_answers,
)
from finops_agent.evals.cases import seed_cases


@pytest.fixture(scope="module")
def two_cases():
    wanted = {"story-credit", "policy-today"}
    return [case for case in seed_cases() if case.case_id in wanted]


def _options(*argv):
    parser = argparse.ArgumentParser()
    add_answer_options(parser)
    return parser.parse_args(list(argv))


def test_saved_answers_load_back_the_same(gold_path, tmp_path, two_cases):
    answers = collect_answers(gold_path, two_cases)
    assert {answer.case_id for answer in answers} == {"story-credit", "policy-today"}
    assert all(answer.model_calls for answer in answers)
    path = tmp_path / "answers.json"
    save_answers(answers, path, models="scripted")
    assert load_answers(path) == answers


def test_code_written_fallbacks_are_left_out_and_old_files_are_filled_in(tmp_path, two_cases):
    """The lowest "supported" real sentence was the code's fallback text, which the
    workflow never checks; it set the real-model threshold to 0.3 instead of 0.5."""
    base = {
        "category": "change",
        "split": "dev",
        "intent": "cost_change",
        "question": "q",
        "evidence": {},
        "params": {},
    }
    old_file = {
        "meta": {},
        "answers": [
            {**base, "case_id": "story-credit", "answer": "Usage did not change."},
            {
                **base,
                "case_id": "policy-today",
                "answer": "I could not produce a checked explanation, so here are the figures:",
            },
        ],
    }
    path = tmp_path / "old.json"
    path.write_text(__import__("json").dumps(old_file), encoding="utf-8")
    loaded = load_answers(path, two_cases)
    assert [answer.answer_source for answer in loaded] == ["model", "fallback"]
    assert [answer.asker_role for answer in loaded] == ["manager", "manager"]
    assert [answer.case_id for answer in model_written(loaded)] == ["story-credit"]


def test_only_runs_the_named_questions_and_keeps_why_they_failed(gold_path, monkeypatch):
    monkeypatch.setenv("FINOPS_MODEL_PROVIDER", "scripted")
    cases = seed_cases()
    options = _options("--models", "env", "--yes", "--only", "story-credit")
    answers, meta = obtain_answers(options, gold_path, cases)
    assert [row["case_id"] for row in meta["golden_results"]] == ["story-credit"]
    assert obtain_answers(_options("--only", "no-such-case"), gold_path, cases) == 2


def test_a_failed_question_keeps_everything_needed_to_see_why(gold_path, monkeypatch):
    """A clarification was once collected but not written to the file."""
    import dataclasses

    from finops_agent.evals.answers import FAILURE_FIELDS

    monkeypatch.setenv("FINOPS_MODEL_PROVIDER", "scripted")
    [credit] = [case for case in seed_cases() if case.case_id == "story-credit"]
    broken = dataclasses.replace(credit, required=("a sentence no answer contains",))
    _, meta = obtain_answers(_options("--models", "env", "--yes"), gold_path, [broken])
    [row] = meta["golden_results"]
    assert row["passed"] is False
    assert set(FAILURE_FIELDS) <= set(row)
    assert row["answer"] and row["validation"]["attempts"] and row["tool_calls"]
    assert row["model_calls"]


def test_the_estimate_prices_every_call(gold_path, two_cases):
    cost = estimate_live_cost(
        gold_path, two_cases, {"haiku": "us.anthropic.claude-sonnet-4-6", "sonnet": "sonnet"}
    )
    assert cost["questions"] == 2 and cost["calls"] > 0
    assert 0 < cost["usd_estimate"] < cost["usd_with_retry_margin"]


def test_a_real_model_run_needs_yes(gold_path, two_cases, monkeypatch, capsys):
    monkeypatch.setenv("FINOPS_MODEL_PROVIDER", "scripted")  # the billed path, for free
    assert obtain_answers(_options("--models", "env"), gold_path, two_cases) == 2
    assert "pass --yes" in capsys.readouterr().out


def test_with_yes_the_answers_and_golden_results_are_kept(
    gold_path, two_cases, tmp_path, monkeypatch
):
    monkeypatch.setenv("FINOPS_MODEL_PROVIDER", "scripted")
    path = tmp_path / "live.json"
    options = _options("--models", "env", "--yes", "--save-answers", str(path))
    answers, meta = obtain_answers(options, gold_path, two_cases)
    assert len(answers) == 2
    assert {row["case_id"] for row in meta["golden_results"]} == {"story-credit", "policy-today"}
    assert meta["estimate"]["calls"] > 0 and meta["usage_of_collected_answers"]["calls"] > 0
    reused, reused_meta = obtain_answers(_options("--answers", str(path)), gold_path, two_cases)
    assert reused == answers and reused_meta["models"] == meta["models"]
