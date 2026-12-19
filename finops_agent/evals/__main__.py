"""python -m finops_agent.evals [--gold PATH] [--output PATH] [--no-matrix] [--no-security]
[--baseline PATH | --no-baseline] [--write-baseline PATH [--baseline-note TEXT]]
[--plant-wrong-amount]

By default the run is compared question by question with the committed baseline
(``finops_agent/evals/baselines/scripted.json``): any question that passed there
and fails now fails the release gate. ``--write-baseline`` saves this run as a
new baseline; do that only after looking at the run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from finops_agent.evals.baseline import DEFAULT_BASELINE, load_baseline, write_baseline
from finops_agent.evals.runner import run_all, summary_lines
from finops_agent.synthetic.gold import (
    GOLD_MODEL_VERSION,
    GoldConfig,
    build_gold,
    gold_version,
    holds_ingested_data,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the offline evaluation")
    parser.add_argument("--gold", type=Path, default=Path("build/gold/small.duckdb"))
    parser.add_argument("--output", type=Path, default=Path("build/evals/report.json"))
    parser.add_argument("--no-matrix", action="store_true")
    parser.add_argument("--no-security", action="store_true")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--no-baseline", action="store_true")
    parser.add_argument("--write-baseline", type=Path, default=None)
    parser.add_argument("--baseline-note", default="")
    parser.add_argument(
        "--plant-wrong-amount",
        action="store_true",
        help="put one wrong amount into one answer: the run must then fail (CI checks this)",
    )
    options = parser.parse_args()
    if holds_ingested_data(options.gold):
        raise SystemExit(
            f"{options.gold} holds real billing data; the evaluation needs a synthetic Gold file"
        )
    found = gold_version(options.gold)
    if found != GOLD_MODEL_VERSION:
        # A file from an older generator would fail questions about newer scenarios.
        if found is not None:
            print(f"Gold data at {options.gold} is {found}; rebuilding as {GOLD_MODEL_VERSION}")
            options.gold.unlink()
        print(f"Building synthetic Gold data at {options.gold} ...")
        build_gold(options.gold, GoldConfig.small())
    baseline = None
    if not options.no_baseline:
        if options.baseline.exists():
            baseline = load_baseline(options.baseline)
        elif options.baseline != DEFAULT_BASELINE:
            print(f"Baseline not found: {options.baseline}")
            return 2
    report = run_all(
        options.gold,
        matrix=not options.no_matrix,
        security=not options.no_security,
        baseline=baseline,
        plant_wrong_amount=options.plant_wrong_amount,
    )
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    for line in summary_lines(report):
        print(line)
    print(f"Report: {options.output}")
    if options.plant_wrong_amount:
        print(f"Planted a wrong amount in: {report.get('planted_wrong_amount') or 'nothing'}")
        if options.write_baseline:
            print("Not writing a baseline from a run with a planted error.")
            return 2
    if options.write_baseline:
        write_baseline(report, options.write_baseline, options.baseline_note)
        print(f"Baseline written: {options.write_baseline}")
    return 0 if report["release_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
