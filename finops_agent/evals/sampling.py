"""The daily quality check: a sample of answers and every high-risk proposal, for a person.

    python -m finops_agent.evals.sampling                  # yesterday (UTC), 5 %
    python -m finops_agent.evals.sampling --day 2026-12-15 --rate 0.05
    python -m finops_agent.evals.sampling --export-incorrect build/evals/new-cases.json

From docs/PROJECT_SPEC.md section 12: each day 5 % of the answers are checked by a
person, and every high-risk proposal is. A proposal is high risk when its
resource is in production or its criticality is high or critical. The sample is
chosen by a hash of the request id, so running the job twice picks the same
answers and a person cannot steer which ones are checked.

Reviewers grade answers through ``/v1/admin/reviews``. Every answer graded
incorrect can be exported as a candidate golden question ("each error found
becomes a new question"): the export holds the question, the user and what the
reviewer wrote, for someone to turn into a case with an expected answer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

DEFAULT_RATE = 0.05
HIGH_RISK_ENVIRONMENTS = frozenset({"prod", "production"})
HIGH_RISK_CRITICALITY = frozenset({"high", "critical"})


def in_sample(request_id: str, rate: float) -> bool:
    digest = hashlib.sha256(request_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 < rate


def is_high_risk(draft: dict[str, Any]) -> bool:
    return (
        str(draft.get("environment", "")).lower() in HIGH_RISK_ENVIRONMENTS
        or str(draft.get("criticality", "")).lower() in HIGH_RISK_CRITICALITY
    )


@dataclass
class SampleReport:
    day: str
    tasks: int = 0
    sampled: list[str] = field(default_factory=list)
    high_risk: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "tasks": self.tasks,
            "sampled": len(self.sampled),
            "high_risk": len(self.high_risk),
        }


def select_for_review(store: Any, day: date, rate: float = DEFAULT_RATE) -> SampleReport:
    since = datetime.combine(day, time(0), UTC).isoformat(timespec="milliseconds")
    until = datetime.combine(day + timedelta(days=1), time(0), UTC).isoformat(
        timespec="milliseconds"
    )
    report = SampleReport(day.isoformat())
    finished = [
        task
        for task in store.tasks_between(since, until)
        if task["status"] not in ("running", "waiting_for_input")
    ]
    report.tasks = len(finished)
    owners = {task["request_id"]: task["user_id"] for task in finished}
    for proposal in store.proposals_between(since, until):
        if is_high_risk(proposal["draft"]):
            request_id = proposal["request_id"]
            if store.queue_review(request_id, proposal["user_id"], "high_risk", report.day):
                report.high_risk.append(request_id)
    for request_id, user_id in owners.items():
        if in_sample(request_id, rate) and store.queue_review(
            request_id, user_id, "sample", report.day
        ):
            report.sampled.append(request_id)
    return report


def export_incorrect(store: Any) -> list[dict[str, Any]]:
    """Answers graded incorrect, as material for new golden questions."""
    cases = []
    for review in store.reviews("incorrect", limit=10_000):
        task = store.get_task(review["request_id"]) or {}
        cases.append(
            {
                "request_id": review["request_id"],
                "user_id": review["user_id"],
                "question": task.get("question"),
                "intent": task.get("intent"),
                "project_id": task.get("project_id"),
                "reviewer": review["reviewer"],
                "reviewer_note": review["note"],
                "versions": task.get("versions"),
            }
        )
    return cases


def main(argv: list[str] | None = None) -> int:
    from finops_agent.persistence.store import Store, create_store_engine

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--day", type=date.fromisoformat, default=None)
    parser.add_argument("--rate", type=float, default=DEFAULT_RATE)
    parser.add_argument("--export-incorrect", type=Path, default=None)
    options = parser.parse_args(argv)
    store = Store(create_store_engine(os.environ.get("FINOPS_STORE_URL") or "build/finops.db"))
    if options.export_incorrect:
        cases = export_incorrect(store)
        options.export_incorrect.parent.mkdir(parents=True, exist_ok=True)
        options.export_incorrect.write_text(json.dumps(cases, indent=2, default=str))
        print(f"{len(cases)} answers graded incorrect written to {options.export_incorrect}")
        return 0
    day = options.day or (datetime.now(UTC).date() - timedelta(days=1))
    print(json.dumps(select_for_review(store, day, options.rate).as_dict()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
