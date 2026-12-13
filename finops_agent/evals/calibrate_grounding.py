"""Calibrate the sentence grounding threshold on the golden set.

python -m finops_agent.evals.calibrate_grounding [--gold PATH] [--output PATH]

Positives: every sentence of answers that passed their golden question.
Negatives: sentences made wrong on purpose (``error_injection.py``): an added
unsupported claim, and the sentence whose amount was moved. Supported
sentences that score low are the cost: one of them sends a correct answer back
for a rewrite, so the false alarm rate is counted per answer, not per sentence.

The threshold is the one that catches the most negatives on dev while failing
at most ``MAX_FALSE_ALARM`` of correct dev answers, and that stays
``SAFETY_MARGIN`` below the lowest supported dev sentence (the answers here are
templated; real ones vary). Holdout is scored once at that threshold and not
used to choose it.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any

from finops_agent.checks.grounding import LocalGroundingScorer, evidence_context, split_sentences
from finops_agent.evals.answers import (
    CollectedAnswer,
    add_answer_options,
    model_written,
    obtain_answers,
)
from finops_agent.evals.cases import matrix_cases, seed_cases
from finops_agent.evals.error_injection import amount_wrong, unsupported_claim
from finops_agent.evals.prod_cases import prod_scenario_cases
from finops_agent.evals.reference import Reference
from finops_agent.synthetic.gold import GoldConfig, build_gold

MAX_FALSE_ALARM = 0.02
SAFETY_MARGIN = 0.1
THRESHOLDS = [round(0.05 * step, 2) for step in range(1, 20)]


def score_answers(answers: list[CollectedAnswer], seed: int = 7) -> list[dict[str, Any]]:
    scorer = LocalGroundingScorer()
    rows = []
    # Code-written fallbacks are never checked by the workflow; they are not data here.
    for answer in model_written(answers):
        rng = random.Random(f"{seed}:{answer.case_id}")
        context = evidence_context(answer.evidence, answer.params)
        positives = [scorer.details(s, context) for s in split_sentences(answer.answer)]
        negatives = []
        claim = unsupported_claim(answer.answer, rng, answer.split)
        negatives.append(("unsupported_claim", scorer.details(claim.planted, context)))
        moved = amount_wrong(answer.answer)
        if moved is not None:
            negatives.append(("amount_wrong", scorer.details(moved.planted, context)))
        rows.append(
            {
                "case_id": answer.case_id,
                "split": answer.split,
                "category": answer.category,
                "positives": [
                    {"sentence": p.sentence, "score": p.score, "missing": list(p.unsupported_words)}
                    for p in positives
                ],
                "negatives": [
                    {"kind": kind, "sentence": n.sentence, "score": n.score}
                    for kind, n in negatives
                ],
            }
        )
    return rows


def rates(rows: list[dict[str, Any]], threshold: float) -> dict[str, Any]:
    answers = len(rows)
    false_alarms = sum(1 for row in rows if any(p["score"] < threshold for p in row["positives"]))
    sentences = [p for row in rows for p in row["positives"]]
    by_kind: dict[str, list[float]] = {}
    for row in rows:
        for negative in row["negatives"]:
            by_kind.setdefault(negative["kind"], []).append(negative["score"])
    caught = {
        kind: round(sum(1 for score in scores if score < threshold) / len(scores), 4)
        for kind, scores in sorted(by_kind.items())
    }
    total_negatives = sum(len(scores) for scores in by_kind.values())
    return {
        "threshold": threshold,
        "answers": answers,
        "answer_false_alarm_rate": round(false_alarms / answers, 4) if answers else None,
        "sentence_false_alarm_rate": (
            round(sum(1 for p in sentences if p["score"] < threshold) / len(sentences), 4)
            if sentences
            else None
        ),
        "detection_by_kind": caught,
        "detection_overall": (
            round(
                sum(1 for scores in by_kind.values() for score in scores if score < threshold)
                / total_negatives,
                4,
            )
            if total_negatives
            else None
        ),
        "negatives": {kind: len(scores) for kind, scores in sorted(by_kind.items())},
    }


def calibrate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    dev = [row for row in rows if row["split"] == "dev"]
    holdout = [row for row in rows if row["split"] == "holdout"]
    sweep = [rates(dev, threshold) for threshold in THRESHOLDS]
    supported = [p["score"] for row in dev for p in row["positives"]]
    # These answers are templated; real ones vary more. Keep a margin below the
    # lowest supported dev sentence so a slightly different wording still passes.
    ceiling = round(min(supported) - SAFETY_MARGIN, 4) if supported else 1.0
    allowed = [
        item
        for item in sweep
        if (item["answer_false_alarm_rate"] or 0) <= MAX_FALSE_ALARM
        and item["threshold"] <= ceiling
    ]
    if allowed:
        chosen = max(allowed, key=lambda item: (item["detection_overall"] or 0, item["threshold"]))
    else:  # nothing meets the bar: report the least bad, and say so
        chosen = min(sweep, key=lambda item: (item["answer_false_alarm_rate"], -item["threshold"]))
    lowest = sorted(
        ({"case_id": row["case_id"], **positive} for row in dev for positive in row["positives"]),
        key=lambda item: item["score"],
    )[:10]
    return {
        "scorer": LocalGroundingScorer.scorer_id,
        "rule": (
            f"highest dev detection with answer false alarms <= {MAX_FALSE_ALARM:.0%} and the "
            f"threshold at least {SAFETY_MARGIN} below the lowest supported dev sentence"
        ),
        "ceiling": ceiling,
        "chosen_threshold": chosen["threshold"],
        "dev": chosen,
        "holdout": rates(holdout, chosen["threshold"]) if holdout else None,
        "dev_sweep": sweep,
        "lowest_supported_sentences_dev": lowest,
        "missed_negatives_dev": [
            {"case_id": row["case_id"], **negative}
            for row in dev
            for negative in row["negatives"]
            if negative["score"] >= chosen["threshold"]
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Calibrate the grounding threshold")
    parser.add_argument("--gold", type=Path, default=Path("build/gold/small.duckdb"))
    parser.add_argument(
        "--output", type=Path, default=Path("build/evals/grounding-calibration.json")
    )
    add_answer_options(parser)
    options = parser.parse_args()
    if not options.gold.exists():
        build_gold(options.gold, GoldConfig.small())
    reference = Reference(options.gold)
    try:
        cases = seed_cases() + prod_scenario_cases() + matrix_cases(reference)
    finally:
        reference.close()
    obtained = obtain_answers(options, options.gold, cases)
    if isinstance(obtained, int):
        return obtained
    answers, meta = obtained
    rows = score_answers(answers)
    report = calibrate(rows)
    report["source"] = meta
    report["answers"] = rows
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"Threshold {report['chosen_threshold']} ({report['rule']})")
    for split in ("dev", "holdout"):
        item = report[split]
        if item:
            print(
                f"  {split}: {item['answers']} answers, answer false alarms "
                f"{item['answer_false_alarm_rate']:.1%}, detection {item['detection_overall']:.1%} "
                f"{item['detection_by_kind']}"
            )
    print(f"Report: {options.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
