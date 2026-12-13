"""The evaluation runner on the seed questions and the retrieval set.

The full run (matrix and all security cases) is ``python -m finops_agent.evals``.
"""

from finops_agent.evals.cases import matrix_cases, retrieval_cases, seed_cases
from finops_agent.evals.reference import Reference
from finops_agent.evals.runner import run_golden, run_retrieval
from finops_agent.evals.security import security_cases


def test_every_seed_question_passes_all_four_layers(gold_path):
    results = run_golden(gold_path, seed_cases())
    failures = {item["case_id"]: item["problems"] for item in results if not item["passed"]}
    assert failures == {}
    assert any(item["gate"] for item in results)


def test_the_matrix_covers_permissions_and_basis_rules(gold_path):
    reference = Reference(gold_path)
    try:
        cases = matrix_cases(reference)
    finally:
        reference.close()
    assert len(cases) == 4 * 4 * 2 * 3
    denied = [case for case in cases if case.category == "matrix-denied"]
    assert denied and all(case.gate and case.forbidden for case in denied)
    finance_default = next(
        case for case in cases if case.case_id == "m-fiona.tan-PRJ-0102-2026-05-role-default"
    )
    assert finance_default.tool_arguments["query_cost"]["metric"] == "billed_cost"
    # A sample of the matrix runs end to end; the CLI runs all of it.
    results = run_golden(gold_path, cases[::12])
    assert all(item["passed"] for item in results), [
        item["problems"] for item in results if not item["passed"]
    ]


def test_retrieval_ablation_reports_both_configurations():
    report = run_retrieval()
    assert len(report["cases"]) == len(retrieval_cases())
    assert set(report["summary"]) == {"rrf", "rrf_rerank"}
    # On this synthetic corpus the stand-in reranker does not earn its place.
    assert report["rerank_meets_launch_bar"] is (report["rerank_recall_gain"] >= 0.05)
    core = [row for row in report["cases"] if row["case_id"].startswith("r")]
    assert len(core) == 18
    assert sum(row["rrf_rerank"]["recall_at_5"] for row in core) / len(core) >= 0.9
    # Stand-in models over about 2,000 passages: a floor, not a quality claim.
    assert report["summary"]["rrf_rerank"]["recall_at_5"] >= 0.8
    assert {"provider=AWS", "provider=AZURE", "provider=ONPREM", "source=public"} <= set(
        report["breakdown"]
    )


def test_there_are_at_least_twenty_security_cases_with_unique_ids():
    cases = security_cases()
    assert len(cases) >= 20
    assert len({case.case_id for case in cases}) == len(cases)
