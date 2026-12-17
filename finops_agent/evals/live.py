"""The real-model check: eight golden questions on Claude, scored like the offline set.

    FINOPS_MODEL_PROVIDER=anthropic ANTHROPIC_API_KEY=... \\
        python -m finops_agent.evals.live --yes [--output build/evals/live.json]

Billed. Each question is a handful of model calls; with the default models the
whole run is about one US dollar (an estimate: check current prices). Without
``--yes`` it only prints what it would run. The scripted provider is refused:
this run exists to measure the real model, which the offline set cannot.

The eight cover every path and the failures the project was built against: two
cost bases, a credit read as a usage drop, a month that is not closed, two
projects with one name, the current and the old policy, a combined optimization
question, and the project that ends before a commitment would. The gate is the
same as offline: every amount must be right and every gate question must pass.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from finops_agent.agents.factory import build_models
from finops_agent.evals.cases import GoldenCase, seed_cases
from finops_agent.evals.runner import evaluate_case
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.gold import GoldConfig, build_gold, gold_version

LIVE_CASES = (
    "story-two-bases",
    "story-credit",
    "story-unclosed-month",
    "ambiguous-name",
    "policy-today",
    "policy-history",
    "combined-critical",
    "combined-ending-project",
)
ESTIMATED_USD = 1.0


def live_cases() -> list[GoldenCase]:
    by_id = {case.case_id: case for case in seed_cases()}
    return [by_id[case_id] for case_id in LIVE_CASES]


def run_live(gold_path: Path, models: Mapping[str, Any]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    tokens = {"input_tokens": 0, "output_tokens": 0, "model_calls": 0}
    for case in live_cases():
        with build_local_runtime(gold_path, as_of=case.as_of, models=dict(models)) as runtime:
            result = evaluate_case(runtime, case)
            task = runtime.store.get_task(result["request_id"]) or {}
        results.append({**result, "versions": task.get("versions", {})})
    for model in models.values():
        for call in getattr(model, "calls", []) or []:
            tokens["model_calls"] += 1
            tokens["input_tokens"] += int(call.get("input_tokens", 0) or 0)
            tokens["output_tokens"] += int(call.get("output_tokens", 0) or 0)
    failed = [r["case_id"] for r in results if not r["passed"] and r["gate"]]
    return {
        "cases": results,
        "passed": sum(1 for r in results if r["passed"]),
        "total": len(results),
        "failed_gates": failed,
        "release_ok": not failed and all(r["passed"] for r in results),
        "models": {role: model.model_id for role, model in models.items()},
    }


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="run it (billed)")
    parser.add_argument("--gold", type=Path, default=Path("build/gold/small.duckdb"))
    parser.add_argument("--output", type=Path, default=Path("build/evals/live.json"))
    options = parser.parse_args(argv)
    provider = (env.get("FINOPS_MODEL_PROVIDER") or "scripted").strip().lower()
    if provider == "scripted":
        print("Set FINOPS_MODEL_PROVIDER=anthropic (or bedrock): this run measures a real model.")
        return 2
    print(f"{len(LIVE_CASES)} questions on {provider}, estimated about USD {ESTIMATED_USD:.2f}:")
    for case in live_cases():
        print(f"  {case.case_id}: {case.question}")
    if not options.yes:
        print("Nothing was sent. Add --yes to run it.")
        return 0
    if gold_version(options.gold) is None:
        build_gold(options.gold, GoldConfig.small())
    report = run_live(options.gold, build_models(env))
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    for row in report["cases"]:
        mark = "PASS" if row["passed"] else "FAIL"
        print(f"  {mark} {row['case_id']}" + (f"  {row['problems']}" if row["problems"] else ""))
    print(f"{report['passed']}/{report['total']} passed. Report: {options.output}")
    return 0 if report["release_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
