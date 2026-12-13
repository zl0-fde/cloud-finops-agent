"""Collect golden answers together with the evidence they were written from.

Calibrating the grounding check and the LLM judge needs answers known to be
correct (they passed every check of their golden question) and the evidence
behind each one. The evidence is read from the request's final graph state.

With ``models`` (see ``agents/factory.build_models``) the answers come from
real models. That run is billed: ``estimate_live_cost`` replays the same
questions on the scripted models first, for free, and prices the calls.
Collected answers are saved to a file (``save_answers``) so the grounding
calibration and the judge use the same answers and nothing is paid for twice.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from finops_agent.evals.cases import GoldenCase
from finops_agent.evals.runner import evaluate_case
from finops_agent.graph.state import Limits
from finops_agent.runtime.local import build_local_runtime

ANSWERED = ("answered", "partial")
# Real replies measured against scripted ones on the same combined question
# (hosted runtime, Sonnet 4.6: 12,615 in / 2,322 out against 9,431 / 850).
LIVE_INPUT_FACTOR, LIVE_OUTPUT_FACTOR = 1.34, 2.73
# USD per million tokens, Claude API list prices (Bedrock is priced by AWS;
# check its pricing page). Matched on the model id.
PRICES = {"haiku": (1.0, 5.0), "sonnet": (3.0, 15.0), "opus": (5.0, 25.0)}


@dataclass(frozen=True)
class CollectedAnswer:
    case_id: str
    category: str
    split: str
    intent: str | None
    question: str
    answer: str
    evidence: dict[str, Any]
    params: dict[str, Any]
    model_calls: list[dict[str, Any]] = field(default_factory=list)
    # "model" for a written answer; "fallback" or "code" when code wrote it (the
    # workflow checks only model drafts, so calibrations skip the others).
    answer_source: str = "model"
    asker_role: str = ""


# Code-written fallback openings (checks/evidence.facts_table, workflow policy
# fallback), to recognise fallbacks in answer files saved before answer_source.
_FALLBACK_MARKERS = (
    "I could not produce a checked explanation",
    "I could not produce a checked summary",
)
# Roles granted to the demo users in identity/seed.py, for files saved before
# asker_role was recorded.
ROLE_OF_USER = {
    "fiona.tan": "finance_analyst",
    "omar.lim": "manager",
    "mei.wong": "manager",
    "ravi.kumar": "cloud_engineer",
    "ada.admin": "admin",
}


# Kept for a question that failed, so the reason can be read without re-running it.
FAILURE_FIELDS = (
    "answer",
    "answer_source",
    "validation",
    "clarification",
    "flags",
    "model_calls",
    "tool_calls",
)


def failure_details(state: dict[str, Any]) -> dict[str, Any]:
    """What a failed question's final state says about why: one list, used both when
    collecting and when writing the file (a field missing from one was lost before)."""
    details = {
        "answer": state.get("answer"),
        "answer_source": state.get("answer_source"),
        "validation": state.get("validation"),
        "clarification": state.get("clarification"),
        "flags": list(state.get("flags") or []),
        "model_calls": list(state.get("model_calls") or []),
        "tool_calls": [
            {key: item.get(key) for key in ("agent", "tool", "status", "arguments", "message")}
            for item in state.get("tool_executions") or []
        ],
    }
    assert set(details) == set(FAILURE_FIELDS)
    return details


def model_written(answers: list[CollectedAnswer]) -> list[CollectedAnswer]:
    """The answers a model wrote; code-written fallbacks are not calibration data."""
    return [answer for answer in answers if answer.answer_source == "model"]


def _eligible(cases: list[GoldenCase]) -> dict[tuple[str, int | None], list[GoldenCase]]:
    groups: dict[tuple[str, int | None], list[GoldenCase]] = defaultdict(list)
    for case in cases:
        if not case.faults and case.expect_outcome in ANSWERED:
            groups[(case.as_of, case.global_tool_calls)].append(case)
    return groups


def collect_answers(
    gold_path: Path,
    cases: list[GoldenCase],
    *,
    models: dict[str, Any] | None = None,
    results: list[dict[str, Any]] | None = None,
) -> list[CollectedAnswer]:
    """Answers that passed their golden question, with no injected fault.

    ``results``, when given, receives every evaluated question (passed or not),
    which with real models is itself a measurement of the golden set.
    """
    collected: list[CollectedAnswer] = []
    for (as_of, budget), group in _eligible(cases).items():
        limits = Limits(global_tool_calls=budget) if budget is not None else None
        with build_local_runtime(gold_path, as_of=as_of, limits=limits, models=models) as rt:
            for case in group:
                result = evaluate_case(rt, case)
                config = {
                    "configurable": {"thread_id": f"{case.user.user_id}/{result['thread_id']}"}
                }
                state = rt.service.graph.get_state(config).values
                if results is not None:
                    if not result["passed"]:
                        result = {**result, **failure_details(state)}
                    results.append(result)
                if not result["passed"] or result["outcome"] not in ANSWERED:
                    continue
                collected.append(
                    CollectedAnswer(
                        case_id=case.case_id,
                        category=case.category,
                        split=case.split,
                        intent=state.get("intent"),
                        question=case.question,
                        answer=state.get("answer") or "",
                        evidence=state.get("evidence") or {},
                        params=state.get("params") or {},
                        model_calls=list(state.get("model_calls") or []),
                        answer_source=state.get("answer_source") or "model",
                        asker_role=(state.get("auth") or {}).get("role", ""),
                    )
                )
    return collected


def save_answers(answers: list[CollectedAnswer], path: Path, **meta: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"meta": meta, "answers": [asdict(answer) for answer in answers]}
    path.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")


def load_answers(path: Path, cases: list[GoldenCase] | None = None) -> list[CollectedAnswer]:
    """Answers saved by ``save_answers``. For files saved before ``answer_source`` and
    ``asker_role`` were recorded, they are filled in from the answer text and, given
    ``cases``, from the golden question's user."""
    data = json.loads(path.read_text(encoding="utf-8"))
    user_of = {case.case_id: case.user.user_id for case in cases or []}
    answers = []
    for item in data["answers"]:
        item = dict(item)
        if "answer_source" not in item:
            fallback = any(marker in item["answer"] for marker in _FALLBACK_MARKERS)
            item["answer_source"] = "fallback" if fallback else "model"
        if not item.get("asker_role") and item["case_id"] in user_of:
            item["asker_role"] = ROLE_OF_USER.get(user_of[item["case_id"]], "")
        answers.append(CollectedAnswer(**item))
    return answers


def _price(model_id: str) -> tuple[float, float]:
    lowered = model_id.lower()
    return next((price for name, price in PRICES.items() if name in lowered), PRICES["sonnet"])


def estimate_live_cost(
    gold_path: Path, cases: list[GoldenCase], model_ids: dict[str, str]
) -> dict[str, Any]:
    """Replay the questions on the scripted models and price their calls as real ones.

    Sizes are characters / 4, scaled by the measured live factors. An estimate:
    real models may retry or rewrite more than the scripted ones.
    """
    from finops_agent.agents.prompts import PROMPTS
    from finops_agent.agents.scripted import ScriptedReasoner

    class Counting(ScriptedReasoner):
        def __init__(self, name: str, role: str) -> None:
            super().__init__(name)
            self.role = role
            self.sizes: list[tuple[int, int]] = []

        def complete(self, task: str, payload: dict[str, Any]) -> Any:
            reply = super().complete(task, payload)
            prompt = len(PROMPTS.get(task, "")) + len(json.dumps(payload, default=str))
            self.sizes.append((prompt, len(reply.text)))
            return reply

    counters = {role: Counting(f"scripted-{role}", role) for role in ("haiku", "sonnet")}
    collect_answers(gold_path, cases, models=counters)
    calls = tokens_in = tokens_out = 0
    usd = 0.0
    for role, counter in counters.items():
        price_in, price_out = _price(model_ids.get(role, "sonnet"))
        role_in = sum(size[0] for size in counter.sizes) / 4 * LIVE_INPUT_FACTOR
        role_out = sum(size[1] for size in counter.sizes) / 4 * LIVE_OUTPUT_FACTOR
        calls += len(counter.sizes)
        tokens_in += round(role_in)
        tokens_out += round(role_out)
        usd += role_in / 1e6 * price_in + role_out / 1e6 * price_out
    return {
        "questions": sum(len(group) for group in _eligible(cases).values()),
        "calls": calls,
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "usd_estimate": round(usd, 2),
        "usd_with_retry_margin": round(usd * 1.5, 2),
    }


def add_answer_options(parser: Any) -> None:
    """--models / --yes / --answers / --save-answers, shared by the calibration commands."""
    parser.add_argument(
        "--models",
        choices=("scripted", "env"),
        default="scripted",
        help="env: real models from FINOPS_MODEL_PROVIDER and FINOPS_*_MODEL_ID (billed)",
    )
    parser.add_argument("--yes", action="store_true", help="allow billed model calls")
    parser.add_argument("--answers", type=Path, help="reuse answers saved by an earlier run")
    parser.add_argument("--save-answers", type=Path, help="save the collected answers here")
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated golden case ids, e.g. to re-run the ones that failed",
    )


def obtain_answers(
    options: Any, gold_path: Path, cases: list[GoldenCase]
) -> tuple[list[CollectedAnswer], dict[str, Any]] | int:
    """The answers to calibrate on, or an exit code when a billed run was not allowed."""
    wanted = {item.strip() for item in (getattr(options, "only", "") or "").split(",") if item}
    if wanted:
        unknown = wanted - {case.case_id for case in cases}
        if unknown:
            print(f"Unknown case ids: {sorted(unknown)}")
            return 2
        cases = [case for case in cases if case.case_id in wanted]
    if options.answers:
        data = json.loads(options.answers.read_text(encoding="utf-8"))
        print(f"Using {len(data['answers'])} saved answers from {options.answers}")
        return load_answers(options.answers, cases), dict(data.get("meta") or {})
    if options.models == "scripted":
        answers = collect_answers(gold_path, cases)
        meta: dict[str, Any] = {"models": "scripted"}
    else:
        import os

        from finops_agent.agents.factory import build_models

        models = build_models()
        model_ids = {role: model.model_id for role, model in models.items()}
        cost = estimate_live_cost(gold_path, cases, model_ids)
        print(
            f"Billed: {cost['questions']} questions, about {cost['calls']} calls to {model_ids}, "
            f"about {cost['input_tokens']:,} input / {cost['output_tokens']:,} output tokens, "
            f"about USD {cost['usd_estimate']} (with retry margin USD "
            f"{cost['usd_with_retry_margin']}; estimate)"
        )
        if not options.yes:
            print("Not run: pass --yes to make these calls.")
            return 2
        results: list[dict[str, Any]] = []
        answers = collect_answers(gold_path, cases, models=models, results=results)
        meta = {
            "models": model_ids,
            "provider": os.environ.get("FINOPS_MODEL_PROVIDER"),
            "estimate": cost,
            "usage_of_collected_answers": usage_of(answers),
            "golden_results": [
                {
                    key: item[key]
                    for key in (
                        "case_id",
                        "split",
                        "passed",
                        "outcome",
                        "problems",
                        *FAILURE_FIELDS,
                    )
                    if key in item
                }
                for item in results
            ],
        }
        passed = sum(1 for item in results if item["passed"])
        print(f"Real models: {passed}/{len(results)} golden questions passed; kept {len(answers)}")
    if options.save_answers:
        save_answers(answers, options.save_answers, **meta)
        print(f"Answers saved: {options.save_answers}")
    return answers, meta


def usage_of(answers: list[CollectedAnswer]) -> dict[str, int]:
    """Tokens the collected answers actually used (from their recorded model calls)."""
    tokens_in = sum(int(call.get("input_tokens") or 0) for a in answers for call in a.model_calls)
    tokens_out = sum(int(call.get("output_tokens") or 0) for a in answers for call in a.model_calls)
    calls = sum(len(answer.model_calls) for answer in answers)
    return {"calls": calls, "input_tokens": tokens_in, "output_tokens": tokens_out}
