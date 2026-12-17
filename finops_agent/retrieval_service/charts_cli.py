"""Read the charts of a PDF, and review the ones code could not verify.

    python -m finops_agent.retrieval_service.charts_cli read POL.pdf --document-id POL-OPS-099 \
        --version 1.0
    python -m finops_agent.retrieval_service.charts_cli list
    python -m finops_agent.retrieval_service.charts_cli approve <chart_id> --reviewer ada.admin
    python -m finops_agent.retrieval_service.charts_cli reject  <chart_id> --reviewer ada.admin

``read`` uses Claude (``ANTHROPIC_API_KEY``, ``FINOPS_SONNET_MODEL_ID``): it is
billed, about one model call per chart. The review queue is in the business
tables at ``FINOPS_STORE_URL``. Verified and approved charts are written as
JSON next to the PDF (``<pdf>.charts.json``) for the index build to pick up.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from finops_agent.persistence.store import Store, create_store_engine
from finops_agent.retrieval_service.charts import (
    ClaudeChartReader,
    apply_reviews,
    extract_charts,
    process_charts,
)


def _store() -> Store:
    return Store(create_store_engine(os.environ.get("FINOPS_STORE_URL") or "build/finops.db"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="charts_cli")
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("read", help="read and check every chart of a PDF (billed)")
    read.add_argument("pdf", type=Path)
    read.add_argument("--document-id", required=True)
    read.add_argument("--version", required=True)
    commands.add_parser("list", help="charts waiting for a person")
    for name in ("approve", "reject"):
        decide = commands.add_parser(name)
        decide.add_argument("chart_id")
        decide.add_argument("--reviewer", required=True)
        decide.add_argument("--note", default="")
    options = parser.parse_args(argv)
    store = _store()

    if options.command == "read":
        import anthropic

        reader = ClaudeChartReader(
            anthropic.Anthropic(),
            os.environ.get("FINOPS_SONNET_MODEL_ID") or "claude-sonnet-5-5",
        )
        charts = extract_charts(options.pdf.read_bytes(), options.document_id, options.version)
        results = apply_reviews(process_charts(charts, reader), store)
        accepted = [
            {"chart_id": r.chart.chart_id, "page": r.chart.page, "status": r.status,
             "description": r.description.model_dump() if r.description else None}
            for r in results if r.indexable
        ]  # fmt: skip
        out = options.pdf.with_suffix(options.pdf.suffix + ".charts.json")
        out.write_text(json.dumps(accepted, indent=2), encoding="utf-8")
        held = sum(1 for r in results if r.status == "needs_review")
        print(f"{len(charts)} charts: {len(accepted)} to index, {held} waiting for review")
        print(f"Written: {out}")
        return 0
    if options.command == "list":
        for item in store.chart_reviews("needs_review"):
            print(f"{item['chart_id']}  page {item['page']}")
            for reason in item["reasons"]:
                print(f"    - {reason}")
        return 0
    decided = store.decide_chart(
        options.chart_id,
        approve=options.command == "approve",
        reviewer=options.reviewer,
        note=options.note,
    )
    print(f"{decided['chart_id']}: {decided['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
