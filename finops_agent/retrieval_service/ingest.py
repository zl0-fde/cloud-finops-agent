"""Builds a new index from source documents and puts it live only if it checks out.

1. Compare each document's version and content hash with the live index. An
   unchanged document keeps its passages and vectors; only new or changed
   documents are split and embedded again.
2. Build a candidate index next to the live one.
3. Validate the candidate: metadata, ids, version date ranges and a few known
   questions that must find their document.
4. Switch the alias to the candidate. If validation fails the alias does not
   move and the candidate is discarded.

A superseded version stays in the index with its end date. It no longer matches
searches for today, and is still found by a search for an earlier date.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import numpy as np

from finops_agent.checks.guardrails import looks_like_injection
from finops_agent.retrieval_service.chunking import (
    MAX_TOKENS,
    OVERLAP_TOKENS,
    REQUIRED_METADATA,
    Chunk,
    chunk_document,
)
from finops_agent.retrieval_service.documents import SourceDocument
from finops_agent.retrieval_service.embedding import Embedder
from finops_agent.retrieval_service.index import (
    CURRENT_ALIAS,
    IndexRegistry,
    KnowledgeIndex,
    diverse_top,
    grouped_hybrid_ranking,
)


@dataclass(frozen=True)
class SmokeQuery:
    """A question whose answer is known to be in one document."""

    query: str
    expect_document_id: str
    as_of: date
    expect_version: str | None = None


@dataclass
class IngestReport:
    index_name: str
    activated: bool = False
    previous_index: str | None = None
    processed: list[str] = field(default_factory=list)  # split and embedded in this run
    reused: list[str] = field(default_factory=list)  # unchanged, carried over
    removed: list[str] = field(default_factory=list)  # in the live index, no longer supplied
    passage_count: int = 0
    problems: list[str] = field(default_factory=list)  # each one blocks activation
    warnings: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.problems


def _label(key: tuple[str, str]) -> str:
    return f"{key[0]} v{key[1]}"


def _ranges_overlap(first: SourceDocument, second: SourceDocument) -> bool:
    start_a, end_a = first.effective_from or date.min, first.effective_to or date.max
    start_b, end_b = second.effective_from or date.min, second.effective_to or date.max
    return start_a <= end_b and start_b <= end_a


class IngestionPipeline:
    def __init__(
        self,
        registry: IndexRegistry,
        embedder: Embedder,
        *,
        alias: str = CURRENT_ALIAS,
        max_tokens: int = MAX_TOKENS,
        overlap_tokens: int = OVERLAP_TOKENS,
        smoke_top_k: int = 5,
    ) -> None:
        self._registry = registry
        self._embedder = embedder
        self._alias = alias
        self._max_tokens = max_tokens
        self._overlap_tokens = overlap_tokens
        self._smoke_top_k = smoke_top_k

    def run(
        self,
        documents: list[SourceDocument],
        *,
        smoke_queries: tuple[SmokeQuery, ...] = (),
        activate: bool = True,
    ) -> IngestReport:
        report = IngestReport(index_name=self._registry.next_name())
        live = self._registry.resolve(self._alias)
        # Vectors from another embedding model cannot be mixed with new ones.
        reusable = live if live and live.embedding_model == self._embedder.model_id else None
        manifest = reusable.manifest() if reusable else {}

        chunks: list[Chunk] = []
        vectors: list[np.ndarray] = []
        seen: set[tuple[str, str]] = set()
        for document in documents:
            if document.key in seen:
                report.problems.append(f"{_label(document.key)} is supplied twice")
                continue
            seen.add(document.key)
            if reusable and manifest.get(document.key) == document.content_hash:
                positions = reusable.positions_of(document.key)
                chunks += [reusable.chunks[position] for position in positions]
                vectors.append(reusable.vectors[positions])
                report.reused.append(_label(document.key))
                continue
            fresh = chunk_document(
                document, max_tokens=self._max_tokens, overlap_tokens=self._overlap_tokens
            )
            if not fresh:
                report.problems.append(f"{_label(document.key)} produced no passages")
                continue
            chunks += fresh
            vectors.append(self._embedder.embed_documents([chunk.index_text for chunk in fresh]))
            report.processed.append(_label(document.key))
        report.removed = sorted(_label(key) for key in manifest if key not in seen)
        report.passage_count = len(chunks)

        matrix = (
            np.vstack(vectors)
            if vectors
            else np.zeros((0, self._embedder.dimensions), dtype=np.float32)
        )
        candidate = KnowledgeIndex.build(report.index_name, self._embedder.model_id, chunks, matrix)
        self._validate(candidate, documents, smoke_queries, report)
        if not report.passed:
            return report  # the candidate is never registered; the alias has not moved
        self._registry.add(candidate)
        if activate:
            report.previous_index = self._registry.switch_alias(candidate.name, self._alias)
            report.activated = True
        return report

    def run_prebuilt(
        self,
        documents: list[SourceDocument],
        chunks: list[Chunk],
        vectors: np.ndarray,
        *,
        embedding_model: str,
        smoke_queries: tuple[SmokeQuery, ...] = (),
        activate: bool = True,
        index_name: str | None = None,
    ) -> IngestReport:
        """Put an index built offline live, after the same checks as a fresh build.

        ``documents`` are the document headers the passages came from; they are
        needed for the version and date checks, not for their text. ``index_name``
        names the index after its content, so the version bundle of an answer
        identifies the exact passages it was searched over.
        """
        report = IngestReport(index_name=index_name or self._registry.next_name())
        if embedding_model != self._embedder.model_id:
            report.problems.append(
                f"The prebuilt vectors are from {embedding_model}, "
                f"the query embedder is {self._embedder.model_id}"
            )
            return report
        seen: set[tuple[str, str]] = set()
        for document in documents:
            if document.key in seen:
                report.problems.append(f"{_label(document.key)} is supplied twice")
            seen.add(document.key)
        with_passages = {(chunk.document_id, chunk.version) for chunk in chunks}
        for key in sorted(seen - with_passages):
            report.problems.append(f"{_label(key)} produced no passages")
        report.processed = [_label(document.key) for document in documents]
        report.passage_count = len(chunks)
        candidate = KnowledgeIndex.build(report.index_name, embedding_model, chunks, vectors)
        self._validate(candidate, documents, smoke_queries, report)
        if not report.passed:
            return report
        self._registry.add(candidate)
        if activate:
            report.previous_index = self._registry.switch_alias(candidate.name, self._alias)
            report.activated = True
        return report

    def _validate(
        self,
        candidate: KnowledgeIndex,
        documents: list[SourceDocument],
        smoke_queries: tuple[SmokeQuery, ...],
        report: IngestReport,
    ) -> None:
        problems, warnings = report.problems, report.warnings
        if not candidate.chunks:
            problems.append("The candidate index is empty")
            return
        identifiers: set[str] = set()
        for chunk in candidate.chunks:
            empty = [name for name in REQUIRED_METADATA if not getattr(chunk, name)]
            if empty:
                problems.append(f"{chunk.chunk_id}: missing {', '.join(empty)}")
            if chunk.chunk_id in identifiers:
                problems.append(f"{chunk.chunk_id}: duplicate passage id")
            identifiers.add(chunk.chunk_id)
            if chunk.token_count > self._max_tokens:
                problems.append(f"{chunk.chunk_id}: {chunk.token_count} tokens is over the limit")
            if looks_like_injection(chunk.text):
                warnings.append(f"{chunk.chunk_id}: text reads like an instruction to the model")

        # Two versions of one document must not be in force on the same day:
        # a search for one date has to find exactly one of them.
        by_document: dict[str, list[SourceDocument]] = {}
        for document in documents:
            by_document.setdefault(document.document_id, []).append(document)
        for versions in by_document.values():
            for position, first in enumerate(versions):
                for second in versions[position + 1 :]:
                    if first.version != second.version and _ranges_overlap(first, second):
                        problems.append(
                            f"{first.document_id}: versions {first.version} and "
                            f"{second.version} are in force at the same time"
                        )

        in_force = {document.key: document for document in documents}
        for smoke in smoke_queries:
            allowed = [
                position
                for position, chunk in enumerate(candidate.chunks)
                if (source := in_force.get((chunk.document_id, chunk.version)))
                and source.in_force_on(smoke.as_of)
            ]
            ranking = grouped_hybrid_ranking(
                candidate, smoke.query, self._embedder.embed_query(smoke.query), allowed
            )
            order = [position for position, _ in ranking.fused]
            found = [
                candidate.chunks[position]
                for position in diverse_top(candidate, order, self._smoke_top_k)
            ]
            hit = any(
                chunk.document_id == smoke.expect_document_id
                and smoke.expect_version in (None, chunk.version)
                for chunk in found
            )
            if not hit:
                wanted = smoke.expect_document_id + (
                    f" v{smoke.expect_version}" if smoke.expect_version else ""
                )
                problems.append(
                    f"Check question did not find {wanted} in the top {self._smoke_top_k}: "
                    f"{smoke.query!r}"
                )
