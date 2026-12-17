"""Builds the knowledge base: load the index, check it, serve.

By default the index built offline and shipped in ``prebuilt/`` is loaded (see
``prebuilt.py``): the synthetic Meridian wiki pages, policies (PDF), procedures
(Word) and catalogues (Excel), and the public AWS, Azure and FinOps references.
The embedding model is chosen with FINOPS_EMBEDDING_MODEL; the default is the
local hashing model, so nothing here calls a paid service unless asked to.

Passing ``documents`` (or ``public_docs``) builds an index from those documents
instead, the way the ingestion pipeline does for an update.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from finops_agent.retrieval_service.documents import (
    SourceDocument,
    load_public_documents,
    packaged_corpus,
)
from finops_agent.retrieval_service.embedding import Embedder, HashingEmbedder
from finops_agent.retrieval_service.index import IndexRegistry
from finops_agent.retrieval_service.ingest import IngestionPipeline, IngestReport, SmokeQuery
from finops_agent.retrieval_service.prebuilt import (
    PREBUILT_DIR,
    PrebuiltIndexError,
    available_models,
    load_prebuilt,
    make_embedder,
)
from finops_agent.retrieval_service.rerank import Reranker
from finops_agent.retrieval_service.revocation import RevocationError, RevocationList
from finops_agent.retrieval_service.service import RetrievalService

# Questions the packaged corpus must answer before a new index goes live.
# The first two pin the version boundary of the commitment policy.
SMOKE_QUERIES = (
    SmokeQuery("Who approves a Savings Plan purchase?", "POL-FIN-003", date(2026, 6, 1), "2.0"),
    SmokeQuery("Who approves a Savings Plan purchase?", "POL-FIN-003", date(2025, 6, 1), "1.0"),
    SmokeQuery("change window for critical production resources", "POL-OPS-004", date(2026, 6, 1)),
    SmokeQuery("is a credit counted as a saving", "POL-FIN-006", date(2026, 6, 1)),
)
# Added for the full index: one per new format and the version boundary of POL-OPS-016.
_INSTANCE_RULES = "compute instance selection: previous-generation types and size limits"
PREBUILT_SMOKE_QUERIES = SMOKE_QUERIES + (
    SmokeQuery(_INSTANCE_RULES, "POL-OPS-016", date(2026, 6, 1), "2.0"),
    SmokeQuery(_INSTANCE_RULES, "POL-OPS-016", date(2025, 6, 1), "1.0"),
    SmokeQuery("m5.xlarge vCPU memory one size down", "CAT-AWS-051", date(2026, 6, 1)),
    SmokeQuery("private cloud charging starts after acceptance proration", "POL-OPS-019",
               date(2026, 6, 1)),
    SmokeQuery("change gp2 volumes to gp3", "SOP-OPS-033", date(2026, 6, 1)),
)  # fmt: skip


@dataclass
class KnowledgeBase:
    service: RetrievalService
    registry: IndexRegistry
    pipeline: IngestionPipeline
    embedder: Embedder
    report: IngestReport
    documents: list[SourceDocument]
    skipped: list[str] = field(default_factory=list)


class KnowledgeBaseNotReady(RuntimeError):
    pass


def build_knowledge_base(
    documents: list[SourceDocument] | None = None,
    *,
    public_docs: Path | None = None,
    embedder: Embedder | None = None,
    reranker: Reranker | None = None,
    smoke_queries: tuple[SmokeQuery, ...] | None = None,
    revocations: RevocationList | None = None,
) -> KnowledgeBase:
    """Ingest the documents and return a ready search service.

    ``revocations`` defaults to the list at FINOPS_REVOCATIONS (in memory when unset).

    With no ``documents`` the packaged corpus is used. Raises if the first
    index fails validation, because there is no earlier index to fall back to.
    """
    if documents is None and public_docs is None and _has_prebuilt(embedder):
        return _load_prebuilt_knowledge_base(
            embedder, reranker, smoke_queries, _revocation_list(revocations)
        )
    use_packaged = documents is None
    sources = list(packaged_corpus() if documents is None else documents)
    skipped: list[str] = []
    if public_docs is not None:
        public, skipped = load_public_documents(public_docs)
        sources += public
    embedder = embedder or HashingEmbedder()
    registry = IndexRegistry()
    pipeline = IngestionPipeline(registry, embedder)
    if smoke_queries is None:
        smoke_queries = SMOKE_QUERIES if use_packaged else ()
    report = pipeline.run(sources, smoke_queries=smoke_queries)
    if not report.activated:
        raise KnowledgeBaseNotReady("; ".join(report.problems))
    service = RetrievalService(
        registry,
        embedder,
        reranker or _default_reranker(),
        revocations=_revocation_list(revocations),
    )
    _warn_revoked(service, report)
    return KnowledgeBase(service, registry, pipeline, embedder, report, sources, skipped)


def _default_reranker() -> Reranker:
    """FINOPS_RERANK_MODEL, or the lexical stand-in when it is not set."""
    from finops_agent.retrieval_service.local_models import make_reranker

    return make_reranker()


def _has_prebuilt(embedder: Embedder | None) -> bool:
    model = embedder.model_id if embedder is not None else None
    models = available_models(PREBUILT_DIR)
    if model is None:
        return bool(models)
    return model in models


def _load_prebuilt_knowledge_base(
    embedder: Embedder | None,
    reranker: Reranker | None,
    smoke_queries: tuple[SmokeQuery, ...] | None,
    revocations: RevocationList,
) -> KnowledgeBase:
    embedder = embedder or make_embedder()
    try:
        prebuilt = load_prebuilt(embedder.model_id, PREBUILT_DIR)
    except PrebuiltIndexError as exc:
        raise KnowledgeBaseNotReady(str(exc)) from None
    registry = IndexRegistry()
    pipeline = IngestionPipeline(registry, embedder)
    report = pipeline.run_prebuilt(
        list(prebuilt.documents),
        list(prebuilt.chunks),
        prebuilt.vectors,
        embedding_model=prebuilt.embedding_model,
        smoke_queries=PREBUILT_SMOKE_QUERIES if smoke_queries is None else smoke_queries,
        index_name=f"finops-kb-{prebuilt.manifest['passages_hash'][:12]}",
    )
    if not report.activated:
        raise KnowledgeBaseNotReady("; ".join(report.problems))
    service = RetrievalService(
        registry, embedder, reranker or _default_reranker(), revocations=revocations
    )
    _warn_revoked(service, report)
    skipped = list(prebuilt.manifest.get("skipped", []))
    return KnowledgeBase(
        service, registry, pipeline, embedder, report, list(prebuilt.documents), skipped
    )


def _revocation_list(revocations: RevocationList | None) -> RevocationList:
    if revocations is not None:
        return revocations
    try:
        return RevocationList.from_environment()
    except RevocationError as exc:
        # Serving without a revocation that should apply is worse than not serving.
        raise KnowledgeBaseNotReady(f"The revocation list cannot be read: {exc}") from None


def _warn_revoked(service: RetrievalService, report: IngestReport) -> None:
    for label in service.revoked_in_live_index():
        report.warnings.append(
            f"{label} is revoked but still in the live index; it is filtered from every "
            "search until the index is rebuilt"
        )
