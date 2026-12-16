"""Retrieval with and without the reranker, for the models in use.

    python -m finops_agent.evals.compare_retrieval [--output build/evals/retrieval.json]

The models come from FINOPS_EMBEDDING_MODEL and FINOPS_RERANK_MODEL (the local
stand-ins when unset), so the same command compares the stand-ins and the real
CPU models:

    FINOPS_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5 \\
    FINOPS_RERANK_MODEL=gte-reranker-modernbert-base \\
    python -m finops_agent.evals.compare_retrieval --output build/evals/retrieval-real.json

It reports Recall@5 and MRR for RRF alone and RRF + rerank, by split and by
group, and the questions that the policy version boundary decides (the same
question before and after a policy changed), which must find the right version.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from finops_agent.contracts.retrieval import SearchRequest
from finops_agent.evals.runner import run_retrieval
from finops_agent.retrieval_service.bootstrap import PREBUILT_SMOKE_QUERIES, build_knowledge_base


def version_checks() -> list[dict[str, object]]:
    """Each smoke query that names a version must find that version first."""
    from finops_agent.contracts import DataScope, Principal

    knowledge = build_knowledge_base()
    admin = Principal(user_id="eval", role="admin", scope=DataScope(all_data=True))
    rows = []
    for query in PREBUILT_SMOKE_QUERIES:
        if not query.expect_version:
            continue
        result = knowledge.service.search(
            admin, SearchRequest(query=query.query, as_of_date=query.as_of), query.as_of
        )
        first = next(
            (p for p in result.passages if p.document_id == query.expect_document_id), None
        )
        rows.append(
            {
                "query": query.query,
                "as_of": query.as_of.isoformat(),
                "expected": f"{query.expect_document_id} v{query.expect_version}",
                "found": f"{first.document_id} v{first.version}" if first else None,
                "ok": bool(first and first.version == query.expect_version),
            }
        )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=Path("build/evals/retrieval.json"))
    options = parser.parse_args()
    retrieval = run_retrieval()
    versions = version_checks()
    knowledge = build_knowledge_base()
    models = {
        "embedding_model": knowledge.embedder.model_id,
        "rerank_model": knowledge.service.rerank_model,
    }
    report = {**models, "retrieval": retrieval, "version_checks": versions}
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    summary = retrieval["summary"]
    print(f"Embedding {models['embedding_model']}, reranker {models['rerank_model']}")
    for name in ("rrf", "rrf_rerank"):
        row = summary[name]
        print(f"  {name:<11} Recall@5 {row['recall_at_5']:.2f} MRR {row['mrr']:.2f}")
    print(f"  rerank gain {retrieval['rerank_recall_gain']:+.2f}")
    print(f"  policy versions: {sum(r['ok'] for r in versions)}/{len(versions)} correct")
    print(f"Report: {options.output}")
    return 0 if all(row["ok"] for row in versions) else 1


if __name__ == "__main__":
    raise SystemExit(main())
