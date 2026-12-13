"""Calibrate a judge with planted errors: detection per error kind, false fails, reasons.

python -m finops_agent.evals.judge_report [--judge checks|bedrock] [--model-id ID]
    [--limit N] [--yes] [--output PATH]

Each correct golden answer is graded as it is and in each wrong version made by
``error_injection.py``. The label of every version is known by construction
(the original is a 2, a version with a planted error is a 0), so no expert
labels are needed and none are invented. Reported, per rubric and error kind:

- detection: share of planted errors scored below 2 (strict: scored 0);
- false fail: share of unchanged correct answers scored below 2;
- reason match: among detected errors, share whose failed criteria name the
  kind of error planted (a check on the judge's reasons);
- valid verdicts: share of replies that were well formed with real quotes;
- weighted kappa between the judge's scores and the constructed labels;
- the same detection for the deterministic checks alone, so the judge's
  added value (what the checks miss) is visible.

``--judge bedrock`` calls a model and is billed: it prints the number of calls
and an estimate first, and runs only with ``--yes``.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any

from finops_agent.checks.citations import validate_combined_answer, validate_policy_answer
from finops_agent.checks.evidence import validate_answer
from finops_agent.checks.grounding import grounding_violations
from finops_agent.evals.answers import (
    CollectedAnswer,
    collect_answers,
    load_answers,
    model_written,
)
from finops_agent.evals.cases import matrix_cases, seed_cases
from finops_agent.evals.error_injection import KINDS, mutate, split_footer
from finops_agent.evals.judge import ChecksJudge, Judge, JudgeInput, judge_evidence
from finops_agent.evals.judge_rubrics import rubric_for
from finops_agent.evals.metrics import weighted_kappa
from finops_agent.evals.prod_cases import prod_scenario_cases
from finops_agent.evals.reference import Reference
from finops_agent.synthetic.gold import GoldConfig, build_gold

# Which criteria a planted error should be blamed on, per rubric.
EXPECTED_CRITERIA = {
    "cost_explanation": {
        "amount_wrong": {"figures_match"},
        "missing_condition": {"one_off_named", "basis_clear", "no_unsupported_claim"},
        "stale_version": {"no_unsupported_claim", "figures_match"},
        "unsupported_claim": {"no_unsupported_claim"},
    },
    "policy_approval": {
        "amount_wrong": {"approvers_complete", "conditions_complete", "no_unsupported_claim"},
        "missing_condition": {"conditions_complete", "approvers_complete"},
        "stale_version": {"version_in_force"},
        "unsupported_claim": {"no_unsupported_claim"},
    },
}
# Rough Bedrock prices for the estimate only (USD per million tokens); check the
# pricing page before relying on them.
PRICE_IN, PRICE_OUT = 3.0, 15.0


def deterministic_codes(answer: CollectedAnswer, text: str) -> list[str]:
    """The checks the workflow runs on a draft, applied to ``text``.

    The workflow checks the draft before code adds the footer (data dates,
    sources, index version), so the footer is cut off here too.
    """
    text = split_footer(text)[0]
    evidence, params = answer.evidence, answer.params
    if answer.intent == "policy_question":
        report = validate_policy_answer(
            text,
            passages=evidence.get("passages", []),
            as_of_date=params.get("as_of_date", ""),
            notes=evidence.get("notes", []),
        )
    else:
        periods: tuple[str, ...] = ()
        if params.get("period_prev"):
            periods = (params["period_prev"], params["period_curr"])
        elif params.get("period_start"):
            periods = tuple({params["period_start"], params["period_end"]})
        if answer.intent == "optimization":
            report = validate_combined_answer(
                text,
                evidence=evidence,
                cost_basis=params.get("cost_basis") if periods else "effective_cost",
                periods=periods,
                assessments=evidence.get("assessments", []),
            )
        else:
            report = validate_answer(
                text, evidence=evidence, cost_basis=params.get("cost_basis"), periods=periods
            )
    codes = [item.code for item in report.violations]
    ungrounded, _ = grounding_violations(text, evidence, params, query=answer.question)
    return codes + [item.code for item in ungrounded]


def variants(answers: list[CollectedAnswer], seed: int = 11) -> list[dict[str, Any]]:
    items = []
    # The judge is calibrated on what the models write; code-written fallbacks are left out.
    for answer in model_written(answers):
        rng = random.Random(f"{seed}:{answer.case_id}")
        rubric = rubric_for(answer.intent)
        evidence = judge_evidence(answer.evidence, answer.params, answer.asker_role)
        base = {"case_id": answer.case_id, "split": answer.split, "rubric": rubric}
        items.append({**base, "kind": "original", "text": answer.answer, "evidence": evidence})
        for kind in KINDS:
            mutation = mutate(answer.answer, kind, rng, answer.split)
            if mutation is not None and mutation.text != answer.answer:
                items.append(
                    {
                        **base,
                        "kind": kind,
                        "text": mutation.text,
                        "planted": mutation.planted,
                        "evidence": evidence,
                    }
                )
    return items


def grade_all(
    items: list[dict[str, Any]], answers: list[CollectedAnswer], judge: Judge
) -> list[dict[str, Any]]:
    by_id = {answer.case_id: answer for answer in answers}
    rows = []
    for item in items:
        answer = by_id[item["case_id"]]
        verdict = judge.grade(
            JudgeInput(
                item["case_id"], item["rubric"], answer.question, item["text"], item["evidence"]
            )
        )
        rows.append(
            {
                **{key: value for key, value in item.items() if key not in ("text", "evidence")},
                "verdict": asdict(verdict),
                "checks": deterministic_codes(answer, item["text"]),
            }
        )
    return rows


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        for split in (row["split"], "all"):
            groups[(split, row["rubric"], row["kind"])].append(row)
    table = {}
    for (split, rubric, kind), group in sorted(groups.items()):
        valid = [row for row in group if row["verdict"]["valid"]]
        scored = [row["verdict"]["score"] for row in valid]
        entry: dict[str, Any] = {
            "items": len(group),
            "valid_verdicts": round(len(valid) / len(group), 4),
            "checks_flag": round(sum(1 for row in group if row["checks"]) / len(group), 4),
        }
        if kind == "original":
            entry["false_fail"] = (
                round(sum(1 for s in scored if s < 2) / len(scored), 4) if scored else None
            )
        else:
            detected = [row for row in valid if row["verdict"]["score"] < 2]
            expected = EXPECTED_CRITERIA[rubric][kind]
            entry["detection"] = round(len(detected) / len(valid), 4) if valid else None
            entry["strict_detection"] = (
                round(sum(1 for s in scored if s == 0) / len(scored), 4) if scored else None
            )
            entry["reason_match"] = (
                round(
                    sum(1 for row in detected if expected & set(row["verdict"]["failed_criteria"]))
                    / len(detected),
                    4,
                )
                if detected
                else None
            )
        table[f"{split}|{rubric}|{kind}"] = entry
    kappa: dict[str, float | None] = {}
    for split in ("dev", "holdout", "all"):
        labelled = [
            ("2" if row["kind"] == "original" else "0", str(row["verdict"]["score"]))
            for row in rows
            if row["verdict"]["valid"] and (split == "all" or row["split"] == split)
        ]
        kappa[split] = (
            round(weighted_kappa([a for a, _ in labelled], [b for _, b in labelled], "012"), 4)
            if labelled
            else None
        )
    return {"by_split_rubric_kind": table, "weighted_kappa_vs_constructed_labels": kappa}


def estimate(items: list[dict[str, Any]]) -> dict[str, float]:
    chars = sum(len(item["text"]) + len(item["evidence"]) + 2500 for item in items)
    tokens_in = chars / 4
    tokens_out = 250 * len(items)
    return {
        "calls": len(items),
        "input_tokens": round(tokens_in),
        "output_tokens": tokens_out,
        "usd_estimate": round(tokens_in / 1e6 * PRICE_IN + tokens_out / 1e6 * PRICE_OUT, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Calibrate a judge with planted errors")
    parser.add_argument("--gold", type=Path, default=Path("build/gold/small.duckdb"))
    parser.add_argument("--judge", choices=("checks", "bedrock"), default="checks")
    parser.add_argument("--model-id", default="us.anthropic.claude-sonnet-4-6")
    parser.add_argument("--region", default="us-west-2")
    parser.add_argument("--limit", type=int, default=0, help="grade at most N variants")
    parser.add_argument("--yes", action="store_true", help="allow billed model calls")
    parser.add_argument("--output", type=Path, default=Path("build/evals/judge-calibration.json"))
    parser.add_argument(
        "--answers",
        type=Path,
        help="grade answers saved by calibrate_grounding --save-answers (e.g. real-model ones)",
    )
    options = parser.parse_args()
    if not options.gold.exists():
        build_gold(options.gold, GoldConfig.small())
    reference = Reference(options.gold)
    try:
        cases = seed_cases() + prod_scenario_cases() + matrix_cases(reference)
    finally:
        reference.close()
    if options.answers:
        answers = load_answers(options.answers, cases)
        print(f"Using {len(answers)} saved answers from {options.answers}")
    else:
        answers = collect_answers(options.gold, cases)
    items = variants(answers)
    if options.limit:
        items = items[: options.limit]
    cost = estimate(items)
    print(f"{len(answers)} correct answers, {len(items)} versions to grade")
    by_id = {answer.case_id: answer for answer in answers}
    if options.judge == "bedrock":
        print(
            f"Billed: {cost['calls']} calls to {options.model_id}, about "
            f"{cost['input_tokens']:,} input / {cost['output_tokens']:,} output tokens, "
            f"about USD {cost['usd_estimate']} (estimate)"
        )
        if not options.yes:
            print("Not run: pass --yes to make these calls.")
            return 2
        from finops_agent.evals.judge import bedrock_judge

        judge: Judge = bedrock_judge(options.model_id, options.region)
    else:
        judge = ChecksJudge(lambda case_id, text: deterministic_codes(by_id[case_id], text))
    rows = grade_all(items, answers, judge)
    report = {"judge": judge.judge_id, "estimate": cost, **summarize(rows), "rows": rows}
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print(f"Judge: {judge.judge_id}")
    for key, entry in report["by_split_rubric_kind"].items():
        if key.startswith("all|"):
            print(f"  {key}: {entry}")
    print(f"  weighted kappa: {report['weighted_kappa_vs_constructed_labels']}")
    print(f"Report: {options.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
