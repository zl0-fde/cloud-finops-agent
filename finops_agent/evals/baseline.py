"""Case-by-case comparison with a saved baseline: no question may go from pass to fail.

An aggregate pass rate can hide a swap: one question fixed, another broken.
The release gate therefore compares each question with the last accepted run.
A question that passed in the baseline and fails now is a regression and blocks
the release, whatever the totals say. Questions that were not run this time
(``--no-matrix``) are reported as not run, not as regressions; new questions
have no baseline yet and are listed so the baseline can be updated on purpose.

The baseline is written only on request (``--write-baseline``), after a person
has looked at the run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BASELINE_FORMAT = 1
UNREVIEWED = "unreviewed"
DEFAULT_BASELINE = Path(__file__).with_name("baselines") / "scripted.json"


def outcomes(report: dict[str, Any]) -> dict[str, bool]:
    """Pass or fail per question, keyed ``golden:<id>``, ``security:<id>``, ``retrieval:<id>``.

    A retrieval question passes when every labelled passage is in the top five
    after reranking. A golden question nobody has reviewed yet is keyed
    ``unreviewed:<id>``: it is compared and reported, but cannot block a release;
    once reviewed it gets a ``golden:`` key and starts as a new question.
    """
    result = {
        f"{'golden' if item.get('reviewed', True) else UNREVIEWED}:{item['case_id']}": bool(
            item["passed"]
        )
        for item in report["golden"]["cases"]
    }
    result.update(
        {
            f"security:{item['case_id']}": bool(item["passed"])
            for item in report["security"]["cases"]
        }
    )
    result.update(
        {
            f"retrieval:{row['case_id']}": row["rrf_rerank"]["recall_at_5"] >= 1.0
            for row in report["retrieval"]["cases"]
        }
    )
    return result


def write_baseline(report: dict[str, Any], path: Path, note: str = "") -> dict[str, Any]:
    data = {
        "format": BASELINE_FORMAT,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "bundle_id": report.get("versions", {}).get("bundle_id"),
        "note": note,
        "outcomes": dict(sorted(outcomes(report).items())),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return data


def load_baseline(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format") != BASELINE_FORMAT:
        raise ValueError(f"Unknown baseline format in {path}: {data.get('format')!r}")
    return data


def compare(report: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    before: dict[str, bool] = baseline["outcomes"]
    now = outcomes(report)
    worse = sorted(key for key, ok in before.items() if ok and key in now and not now[key])
    return {
        "baseline_bundle_id": baseline.get("bundle_id"),
        "baseline_created_at": baseline.get("created_at"),
        # passed before, fail now: blocks release
        "regressions": [key for key in worse if not key.startswith(f"{UNREVIEWED}:")],
        "unreviewed_regressions": [key for key in worse if key.startswith(f"{UNREVIEWED}:")],
        "fixed": sorted(key for key, ok in before.items() if not ok and now.get(key)),
        "still_failing": sorted(
            key for key, ok in before.items() if not ok and key in now and not now[key]
        ),
        "not_run": sorted(key for key in before if key not in now),
        "new": sorted(key for key in now if key not in before),
    }
