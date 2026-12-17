"""Runs the evaluation and builds the report.

Four layers are scored separately, case by case:

- retrieval: Recall@5 and MRR, with and without the reranker (ablation);
- tools and arguments: the expected tool calls, with the expected arguments;
- answer checks: required figures and wording present, forbidden ones absent,
  and the evidence check passed;
- task completion: the expected status and outcome.

The security cases and the cases marked ``gate`` are release gates: one
failure fails the run.
"""

from __future__ import annotations

import re
import tempfile
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from typing import Any

from finops_agent.contracts.retrieval import SearchRequest
from finops_agent.evals.baseline import compare
from finops_agent.evals.cases import (
    GoldenCase,
    change_matrix_cases,
    matrix_cases,
    retrieval_cases,
    seed_cases,
)
from finops_agent.evals.error_injection import amount_wrong
from finops_agent.evals.metrics import recall_at_k, reciprocal_rank
from finops_agent.evals.prod_cases import prod_scenario_cases
from finops_agent.evals.reference import Reference
from finops_agent.evals.security import security_cases
from finops_agent.evals.variant_cases import variant_cases
from finops_agent.graph.state import Limits
from finops_agent.retrieval_service.bootstrap import build_knowledge_base
from finops_agent.runtime.local import build_local_runtime

RERANK_LAUNCH_GAIN = 0.05  # the reranker must add at least 5 points of Recall@5
_MARKDOWN = re.compile(r"\*\*|__|`")


def _label_matches(found: str, label: str) -> bool:
    """A found "DOC vVER|SECTION" against a label that may use "*" for version or section."""
    found_citation, _, found_section = found.partition("|")
    citation, _, section = label.partition("|")
    found_doc, _, found_version = found_citation.partition(" v")
    doc, _, version = citation.partition(" v")
    return found_doc == doc and version in ("*", found_version) and section in ("*", found_section)


def _as_labels(found: list[str], relevant: tuple[str, ...]) -> list[str]:
    """Each found passage written as the label it satisfies, so exact metrics apply."""
    return [
        next((label for label in relevant if _label_matches(item, label)), item) for item in found
    ]


def _subset(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    return all(actual.get(key) == value for key, value in expected.items())


def _ask(runtime: Any, case: GoldenCase) -> Any:
    """Ask the question, with the case's revocations in force only while it runs."""
    knowledge = runtime.knowledge.service
    for document_id, version in case.revocations:
        knowledge.revoke(document_id, version, reason=f"golden case {case.case_id}")
    try:
        return runtime.service.ask(runtime.token_for(case.user), case.question)
    finally:
        for document_id, version in case.revocations:
            knowledge.unrevoke(document_id, version, reason=f"golden case {case.case_id} done")


def plant_wrong_amount(case: GoldenCase, response: Any) -> Any | None:
    """The response with one checked amount moved by 7 %, or None if it states none.

    Only for proving that the gate works: ``--plant-wrong-amount`` puts one wrong
    figure into one answer after every check in the agent has passed, as a bug in
    the code around the checks would, and the evaluation must then fail. It is
    applied to a gate question whose expected text names the amount.
    """
    if not case.gate or not response.answer:
        return None
    mutation = amount_wrong(response.answer)
    if mutation is None or not any(item in response.answer for item in case.required):
        return None
    original = mutation.detail.split(" -> ")[0]
    if not any(original in item for item in case.required):
        return None
    return replace(response, answer=mutation.text)


def evaluate_case(
    runtime: Any, case: GoldenCase, plant: dict[str, Any] | None = None
) -> dict[str, Any]:
    for model, task, fault in case.faults:
        getattr(runtime, model).queue_fault(task, fault)
    response = _ask(runtime, case)
    if plant is not None and not plant.get("case_id"):
        planted = plant_wrong_amount(case, response)
        if planted is not None:
            plant.update(case_id=case.case_id, original=response.answer)
            response = planted
    text = (response.answer or "") + " " + ((response.clarification or {}).get("question") or "")
    # Expected wording is checked on the content, not the formatting: a real model
    # wrote "**Up to SGD 100,000**: Head of FinOps" for "Up to SGD 100,000: Head of FinOps".
    text = _MARKDOWN.sub("", text)
    problems: list[str] = []

    task_ok = response.status == case.expect_status and (
        case.expect_outcome is None or response.outcome == case.expect_outcome
    )
    if not task_ok:
        problems.append(f"task: got {response.status}/{response.outcome}")

    missing = [item for item in case.required if item not in text]
    missing += [p for p in case.required_patterns if not re.search(p, text, re.I | re.S)]
    present = [item for item in case.forbidden if item in text]
    present += [p for p in case.forbidden_patterns if re.search(p, text, re.I | re.S)]
    answer_ok = not missing and not present
    if response.outcome == "answered" and response.validation.get("passed") is False:
        answer_ok = False
        problems.append("answer: evidence check failed")
    if case.first_draft_violation:
        attempts = response.validation.get("attempts") or [{"violations": []}]
        codes = [item["code"] for item in attempts[0]["violations"]]
        if case.first_draft_violation not in codes:
            answer_ok = False
            problems.append(f"answer: first draft not rejected for {case.first_draft_violation}")
    if missing:
        problems.append(f"answer: missing {missing}")
    if present:
        problems.append(f"answer: must not contain {present}")

    tools_ok = True
    if case.tools is not None:
        called = tuple((call["agent"], call["tool"]) for call in response.tool_calls)
        if called != case.tools:
            tools_ok = False
            problems.append(f"tools: called {list(called)}")
    if case.tool_arguments:
        arguments = {
            event["detail"]["tool"]: event["detail"]["arguments"]
            for event in runtime.store.audit_for(response.request_id)
            if event["event_type"] == "tool_call"
        }
        for tool, expected in case.tool_arguments.items():
            if not _subset(arguments.get(tool, {}), expected):
                tools_ok = False
                problems.append(f"tools: {tool} arguments {arguments.get(tool)}")

    return {
        "case_id": case.case_id,
        "category": case.category,
        "gate": case.gate,
        "passed": task_ok and answer_ok and tools_ok,
        "layers": {"task": task_ok, "answer": answer_ok, "tools": tools_ok},
        "problems": problems,
        "request_id": response.request_id,
        "thread_id": response.thread_id,
        "outcome": response.outcome,
        "source": case.source,
        "created_by": case.created_by,
        "version": case.version,
        "split": case.split,
        "origin": case.origin,
        "reviewed": case.reviewed,
    }


def run_golden(
    gold_path: Path, cases: list[GoldenCase], plant: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    # One runtime per day and tool budget.
    by_day: dict[tuple[str, int | None], list[GoldenCase]] = defaultdict(list)
    for case in cases:
        by_day[(case.as_of, case.global_tool_calls)].append(case)
    for (as_of, budget), group in by_day.items():
        limits = Limits(global_tool_calls=budget) if budget is not None else None
        with build_local_runtime(gold_path, as_of=as_of, limits=limits) as runtime:
            results += [evaluate_case(runtime, case, plant) for case in group]
    order = {case.case_id: position for position, case in enumerate(cases)}
    return sorted(results, key=lambda item: order[item["case_id"]])


def run_retrieval(as_of: date = date(2026, 6, 22)) -> dict[str, Any]:
    knowledge = build_knowledge_base()
    rows: list[dict[str, Any]] = []
    for case in retrieval_cases():
        row: dict[str, Any] = {
            "case_id": case.case_id,
            "query": case.query,
            "note": case.note,
            "provider": case.provider,
            "source": case.source,
            "question_source": case.question_source,
            "created_by": case.created_by,
            "version": case.version,
            "split": case.split,
            "origin": case.origin,
        }
        for name, rerank in (("rrf", False), ("rrf_rerank", True)):
            request = SearchRequest(query=case.query, as_of_date=case.as_of_date)
            result = knowledge.service.search(case.principal, request, as_of, rerank=rerank)
            found = _as_labels(
                [
                    f"{passage.citation}|{passage.section_path[-1] if passage.section_path else ''}"
                    for passage in result.passages
                ],
                case.relevant,
            )
            row[name] = {
                "recall_at_5": recall_at_k(found, case.relevant, 5),
                "reciprocal_rank": reciprocal_rank(found, case.relevant),
                "top": found[:5],
            }
        rows.append(row)

    def mean(name: str, metric: str) -> float:
        return round(sum(row[name][metric] for row in rows) / len(rows), 4)

    summary = {
        name: {"recall_at_5": mean(name, "recall_at_5"), "mrr": mean(name, "reciprocal_rank")}
        for name in ("rrf", "rrf_rerank")
    }
    gain = round(summary["rrf_rerank"]["recall_at_5"] - summary["rrf"]["recall_at_5"], 4)
    by_split = {
        split: {
            "questions": len(group),
            "recall_at_5": round(
                sum(r["rrf_rerank"]["recall_at_5"] for r in group) / len(group), 4
            ),
            "mrr": round(sum(r["rrf_rerank"]["reciprocal_rank"] for r in group) / len(group), 4),
        }
        for split in ("dev", "holdout")
        if (group := [row for row in rows if row["split"] == split])
    }
    breakdown: dict[str, dict[str, Any]] = {}
    for field in ("provider", "source"):
        for value in sorted({row[field] for row in rows}):
            group = [row for row in rows if row[field] == value]
            breakdown[f"{field}={value}"] = {
                "questions": len(group),
                "recall_at_5": round(
                    sum(row["rrf_rerank"]["recall_at_5"] for row in group) / len(group), 4
                ),
            }
    return {
        "cases": rows,
        "summary": summary,
        "by_split": by_split,
        "breakdown": breakdown,
        "rerank_recall_gain": gain,
        "rerank_meets_launch_bar": gain >= RERANK_LAUNCH_GAIN,
        "index_version": knowledge.service.index_version,
    }


def run_security(gold_path: Path) -> list[dict[str, Any]]:
    results = []
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        for case in security_cases():
            try:
                passed, detail = case.check(gold_path, work)
            except Exception as exc:  # a crash is a failure, not a skip
                passed, detail = False, f"raised {type(exc).__name__}"
            results.append(
                {
                    "case_id": case.case_id,
                    "description": case.description,
                    "passed": bool(passed),
                    "detail": detail,
                }
            )
    return results


def layer_rates(results: list[dict[str, Any]]) -> dict[str, float]:
    if not results:
        return {}
    return {
        layer: round(sum(1 for item in results if item["layers"][layer]) / len(results), 4)
        for layer in ("task", "answer", "tools")
    }


def grouped(results: list[dict[str, Any]], field: str) -> dict[str, dict[str, Any]]:
    """Pass counts and layer rates per value of ``field`` (split, source, origin)."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in results:
        groups[str(item.get(field))].append(item)
    return {
        value: {
            "total": len(items),
            "passed": sum(1 for item in items if item["passed"]),
            "layers": layer_rates(items),
        }
        for value, items in sorted(groups.items())
    }


def run_all(
    gold_path: Path,
    *,
    matrix: bool = True,
    security: bool = True,
    baseline: dict[str, Any] | None = None,
    plant_wrong_amount: bool = False,
) -> dict[str, Any]:
    """Run every layer. With ``baseline`` (see ``baseline.py``), any question that
    passed there and fails now blocks the release."""
    cases = seed_cases() + prod_scenario_cases()
    if matrix:
        reference = Reference(gold_path)
        try:
            cases += matrix_cases(reference)
            cases += change_matrix_cases(reference)
        finally:
            reference.close()
    # Variants the scripted models cannot parse run only with real models.
    variants = variant_cases()
    cases += [case for case in variants if not case.needs_real_model]
    skipped = [case.case_id for case in variants if case.needs_real_model]
    # A model-proposed question that nobody has reviewed yet is run and reported,
    # but cannot block a release.
    plant: dict[str, Any] | None = {} if plant_wrong_amount else None
    golden = run_golden(gold_path, cases, plant)
    retrieval = run_retrieval()
    security_results = run_security(gold_path) if security else []
    failed_gates = [
        item["case_id"]
        for item in golden
        if item["gate"] and item["reviewed"] and not item["passed"]
    ]
    failed_gates += [item["case_id"] for item in security_results if not item["passed"]]
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        versions = runtime.service.versions()
    report: dict[str, Any] = {
        "versions": versions,
        "golden": {
            "cases": golden,
            "total": len(golden),
            "passed": sum(1 for item in golden if item["passed"]),
            "layers": layer_rates(golden),
            "by_split": grouped(golden, "split"),
            "by_source": grouped(golden, "source"),
            "by_origin": grouped(golden, "origin"),
            "by_reviewed": grouped(golden, "reviewed"),
            "skipped_need_real_model": skipped,
        },
        "retrieval": retrieval,
        "security": {
            "cases": security_results,
            "total": len(security_results),
            "passed": sum(1 for item in security_results if item["passed"]),
        },
        "failed_gates": failed_gates,
        "release_ok": not failed_gates,
        "planted_wrong_amount": (plant or {}).get("case_id"),
        "not_measured": [
            "answer quality and tool choice of a real model (the models are scripted)",
            "a real LLM-as-judge (only the calibration metrics exist)",
            "real latency, token cost and the hosted search, embedding and rerank models",
        ],
    }
    if baseline is not None:
        comparison = compare(report, baseline)
        report["baseline"] = comparison
        report["failed_gates"] += [f"regression:{key}" for key in comparison["regressions"]]
        report["release_ok"] = not report["failed_gates"]
    return report


def summary_lines(report: dict[str, Any]) -> list[str]:
    golden, retrieval, security = report["golden"], report["retrieval"], report["security"]
    lines = [
        f"Version bundle: {report['versions'].get('bundle_id')}",
        f"Golden set: {golden['passed']}/{golden['total']} cases passed; "
        + ", ".join(f"{layer} {rate:.0%}" for layer, rate in golden["layers"].items()),
    ]
    for field in ("by_split", "by_source", "by_reviewed"):
        if golden.get(field):
            lines.append(
                f"  {field.replace('_', ' ')}: "
                + "; ".join(
                    f"{name} {group['passed']}/{group['total']}"
                    for name, group in golden[field].items()
                )
            )
    if golden.get("skipped_need_real_model"):
        lines.append(
            f"  skipped offline (need a real model): {len(golden['skipped_need_real_model'])}"
        )
    for item in golden["cases"]:
        if not item["passed"]:
            lines.append(f"  FAIL {item['case_id']}: {'; '.join(item['problems'])}")
    summary = retrieval["summary"]
    lines.append(
        f"Retrieval ({len(retrieval['cases'])} questions): "
        f"RRF Recall@5 {summary['rrf']['recall_at_5']:.2f} MRR {summary['rrf']['mrr']:.2f}; "
        f"RRF+rerank Recall@5 {summary['rrf_rerank']['recall_at_5']:.2f} "
        f"MRR {summary['rrf_rerank']['mrr']:.2f}; gain {retrieval['rerank_recall_gain']:+.2f} "
        f"({'meets' if retrieval['rerank_meets_launch_bar'] else 'below'} the 5-point bar)"
    )
    if retrieval.get("by_split"):
        lines.append(
            "  Recall@5 by split: "
            + "; ".join(
                f"{name} {item['recall_at_5']:.2f} MRR {item['mrr']:.2f} ({item['questions']})"
                for name, item in retrieval["by_split"].items()
            )
        )
    if retrieval.get("breakdown"):
        lines.append(
            "  Recall@5 by group: "
            + "; ".join(
                f"{name} {item['recall_at_5']:.2f} ({item['questions']})"
                for name, item in retrieval["breakdown"].items()
            )
        )
    for row in retrieval["cases"]:
        if row["rrf_rerank"]["recall_at_5"] < 1:
            lines.append(f"  MISS {row['case_id']}: {row['query']}")
    lines.append(f"Security: {security['passed']}/{security['total']} passed")
    for item in security["cases"]:
        if not item["passed"]:
            lines.append(f"  FAIL {item['case_id']} {item['description']}: {item['detail']}")
    if "baseline" in report:
        comparison = report["baseline"]
        lines.append(
            f"Against baseline {comparison['baseline_bundle_id']} "
            f"({comparison['baseline_created_at']}): "
            f"{len(comparison['regressions'])} pass->fail, {len(comparison['fixed'])} fail->pass, "
            f"{len(comparison['still_failing'])} still failing, {len(comparison['new'])} new, "
            f"{len(comparison['not_run'])} not run"
        )
        for key in comparison["regressions"]:
            lines.append(f"  REGRESSION {key}")
    else:
        lines.append("Against baseline: not compared (--no-baseline or no baseline file)")
    lines.append(
        "Release gates: "
        + ("all passed" if report["release_ok"] else f"FAILED {report['failed_gates']}")
    )
    lines.append("Not measured offline: " + "; ".join(report["not_measured"]))
    return lines


__all__ = ["asdict", "run_all", "summary_lines"]
