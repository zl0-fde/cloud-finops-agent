"""Hybrid search over the knowledge base.

One search runs four steps in this order:

1. Filter: keep only passages the caller may read, of the requested document
   types, in force on the requested date. Filtering comes first, so a passage
   the caller may not read never reaches a ranking, a model or a log.
2. Recall: keyword search (BM25) and vector search, 20 candidates each.
3. Fuse: reciprocal rank fusion (k = 60), keep the top 20.
4. Rerank: score the question against each candidate and keep the top 5.

Recall runs per source group (internal text, internal records such as catalogue
rows, public references), so a long vendor guide cannot fill the candidate pool
on its own. The top 5 keep the best passage of each group and at most 2
passages of one document. A passage that cites a governing clause ("POL-FIN-003
v2.0 section 3") brings that clause in after it (``expand_references``).
"""

from __future__ import annotations

import time
from datetime import date, datetime
from typing import Literal

from finops_agent.contracts.principal import Principal
from finops_agent.contracts.retrieval import (
    Passage,
    RetrievalProvenance,
    RetrievalResult,
    SearchRequest,
)
from finops_agent.retrieval_service.chunking import Chunk
from finops_agent.retrieval_service.documents import ALL_UNITS
from finops_agent.retrieval_service.embedding import Embedder
from finops_agent.retrieval_service.index import (
    CURRENT_ALIAS,
    REFERENCE,
    RRF_K,
    IndexRegistry,
    KnowledgeIndex,
    diverse_top,
    expand_references,
    grouped_hybrid_ranking,
    source_group,
)
from finops_agent.retrieval_service.rerank import Reranker
from finops_agent.retrieval_service.revocation import Revocation, RevocationList
from finops_agent.retrieval_service.vocabulary import Vocabulary, is_governance_question

CANDIDATES_PER_RETRIEVER = 20
FUSED_CANDIDATES = 20
# If even the best candidate scores below this, nothing matches the question
# well enough to answer from, and the search reports that nothing was found.
# The value is tuned for the local stand-in reranker.
MIN_RERANK_SCORE = 0.3


def business_units_of(principal: Principal) -> frozenset[str] | None:
    """Institution codes the caller belongs to; ``None`` means every unit."""
    if principal.scope.all_data:
        return None
    return frozenset(code.split("-")[0] for code in principal.scope.department_codes)


def may_read(chunk: Chunk, principal: Principal, units: frozenset[str] | None) -> bool:
    if chunk.access_roles and principal.role not in chunk.access_roles:
        return False
    if ALL_UNITS in chunk.business_units or units is None:
        return True
    return bool(units.intersection(chunk.business_units))


def in_force(chunk: Chunk, day: date) -> bool:
    if chunk.effective_from and day < chunk.effective_from:
        return False
    return not (chunk.effective_to and day > chunk.effective_to)


class RetrievalService:
    def __init__(
        self,
        registry: IndexRegistry,
        embedder: Embedder,
        reranker: Reranker,
        *,
        alias: str = CURRENT_ALIAS,
        revocations: RevocationList | None = None,
    ) -> None:
        self._registry = registry
        self._embedder = embedder
        self._reranker = reranker
        self._alias = alias
        self._revocations = revocations if revocations is not None else RevocationList()
        self._vocabularies: dict[str, Vocabulary] = {}  # per index: its glossary

    def _vocabulary(self, index: KnowledgeIndex) -> Vocabulary:
        if index.name not in self._vocabularies:
            self._vocabularies[index.name] = Vocabulary.from_chunks(index.chunks)
        return self._vocabularies[index.name]

    @property
    def index_version(self) -> str:
        """The live index, with the revocation list version once anything was revoked."""
        name = self._registry.alias_target(self._alias) or ""
        revision = self._revocations.version
        return f"{name}+{revision}" if name and revision else name

    @property
    def revocations(self) -> RevocationList:
        return self._revocations

    def revoke(
        self,
        document_id: str,
        version: str | None,
        *,
        reason: str,
        revoked_at: datetime | str | None = None,
        mode: Literal["all", "from_revoked_at"] = "all",
        by: str = "",
    ) -> Revocation:
        """Take a document version (or every version, with ``version=None``) out of
        every later search at once. See ``revocation.py``."""
        return self._revocations.revoke(
            document_id, version, reason=reason, revoked_at=revoked_at, mode=mode, by=by
        )

    def unrevoke(
        self, document_id: str, version: str | None, *, reason: str, by: str = ""
    ) -> Revocation:
        return self._revocations.unrevoke(document_id, version, reason=reason, by=by)

    def revoked_in_live_index(self) -> list[str]:
        """Revoked versions that the live index still holds: rebuild to drop them."""
        index = self._registry.resolve(self._alias)
        if index is None:
            return []
        held = {(chunk.document_id, chunk.version) for chunk in index.chunks}
        found = []
        for item in self._revocations.active():
            versions = sorted(
                v for d, v in held if d == item.document_id and item.version in ("*", v)
            )
            found += [f"{item.document_id} v{version}" for version in versions]
        return found

    @property
    def rerank_model(self) -> str:
        return self._reranker.model_id

    def search(
        self,
        principal: Principal,
        request: SearchRequest,
        as_of: date,
        *,
        rerank: bool = True,
    ) -> RetrievalResult:
        """Search as ``principal``. ``as_of`` is the server's date, used unless the
        request asks for an earlier point in time. ``rerank=False`` stops after
        fusion, for comparing the two configurations in evaluation."""
        started = time.perf_counter()
        index = self._registry.resolve(self._alias)
        if index is None:
            return RetrievalResult(
                status="error", error_code="unavailable", message="No knowledge index is live."
            )
        if index.embedding_model != self._embedder.model_id:
            return RetrievalResult(
                status="error",
                error_code="index_model_mismatch",
                message="The live index was built with a different embedding model.",
            )
        day = request.as_of_date or as_of
        notes: list[str] = []
        if request.as_of_date and request.as_of_date > as_of:
            return RetrievalResult(
                status="invalid_request",
                error_code="invalid_request",
                message="as_of_date: must not be in the future",
            )
        if request.as_of_date and request.as_of_date != as_of:
            notes.append(f"Versions in force on {day.isoformat()}, not today's versions.")

        units = business_units_of(principal)
        allowed: list[int] = []
        revoked: dict[tuple[str, str], Revocation] = {}
        for position, chunk in enumerate(index.chunks):
            if not (
                may_read(chunk, principal, units)
                and in_force(chunk, day)
                and (not request.doc_types or chunk.doc_type in request.doc_types)
                and (
                    request.cloud_provider is None
                    or chunk.cloud_provider in ("ALL", request.cloud_provider)
                )
            ):
                continue
            # Revoked versions leave before ranking, like any other filter.
            key = (chunk.document_id, chunk.version)
            if key not in revoked:
                hit = self._revocations.excluding(chunk.document_id, chunk.version, day)
                if hit is not None:
                    revoked[key] = hit
            if key in revoked:
                continue
            allowed.append(position)
        # Only versions the caller could otherwise read are named, so a note never
        # reveals a document outside the caller's scope.
        for (document_id, version), item in sorted(revoked.items()):
            notes.append(
                f"{document_id} v{version} was revoked on {item.at[:10]} and is not used"
                f" ({item.reason})."
            )
        unit_label = "ALL" if units is None else ",".join(sorted(units)) or "(group-wide)"
        filters = [
            f"role={principal.role}",
            f"business_units={unit_label}",
            f"in_force_on={day.isoformat()}",
        ]
        if request.doc_types:
            filters.append(f"doc_types={','.join(request.doc_types)}")
        if request.cloud_provider:
            filters.append(f"cloud_provider={request.cloud_provider}")
        if revoked:
            filters.append(f"revoked={len(revoked)}")

        vocabulary = self._vocabulary(index)
        recall_query = vocabulary.expand(request.query)
        ranking = grouped_hybrid_ranking(
            index,
            recall_query,
            self._embedder.embed_query(recall_query),
            allowed,
            per_retriever=CANDIDATES_PER_RETRIEVER,
            limit=FUSED_CANDIDATES,
        )
        keyword_rank = ranking.keyword_rank
        vector_rank = ranking.vector_rank
        fused_rank = {position: rank for rank, (position, _) in enumerate(ranking.fused, start=1)}
        order = [position for position, _ in ranking.fused]
        scores: dict[int, float] = {}
        match: dict[int, float] = {}
        if rerank and order:
            texts = [
                " > ".join([index.chunks[position].title, *index.chunks[position].section_path])
                + "\n\n"
                + index.chunks[position].text
                for position in order
            ]
            scorer = getattr(self._reranker, "score_with_match", None)
            # Question and candidates in one vocabulary: "signs off" and "Reserved
            # Instance" are compared as "approve" and "RI".
            question = vocabulary.canonical(request.query)
            texts = [vocabulary.canonical(text) for text in texts]
            if scorer is not None:
                ranked, matched = scorer(question, texts)
            else:
                ranked = matched = self._reranker.score(question, texts)
            scores = dict(zip(order, ranked, strict=True))
            match = dict(zip(order, matched, strict=True))
            order = sorted(order, key=lambda position: (-scores[position], fused_rank[position]))
            if max(match.values()) < MIN_RERANK_SCORE:
                order = []  # no candidate matches the question: report nothing found
        eligible = (
            {position for position in order if match[position] >= MIN_RERANK_SCORE}
            if scores
            else None
        )
        top = diverse_top(index, order, request.top_k, eligible=eligible)
        if is_governance_question(request.query):
            # What Meridian requires or allows is decided by its own documents: internal
            # passages that match the question come before public vendor pages.
            top = sorted(
                top,
                key=lambda position: (
                    source_group(index.chunks[position]) == REFERENCE
                    or (eligible is not None and position not in eligible),
                    top.index(position),
                ),
            )
            filters.append("order=internal_first")
        selected = expand_references(index, top, set(allowed), request.top_k)

        passages = [
            Passage(
                passage_id=chunk.chunk_id,
                document_id=chunk.document_id,
                version=chunk.version,
                title=chunk.title,
                doc_type=chunk.doc_type,
                section_path=chunk.section_path,
                page=chunk.page,
                source_format=chunk.source_format,
                effective_from=chunk.effective_from,
                effective_to=chunk.effective_to,
                cloud_provider=chunk.cloud_provider,
                business_units=chunk.business_units,
                source_uri=chunk.source_uri,
                citation=chunk.citation,
                text=chunk.text,
                bm25_rank=keyword_rank.get(position),
                vector_rank=vector_rank.get(position),
                # A cited clause outside the fused list takes the rank of the passage citing it.
                fused_rank=fused_rank.get(position) or fused_rank.get(cited_by, 0),
                rerank_score=scores.get(position),
                cited_by=index.chunks[cited_by].chunk_id if cited_by is not None else None,
            )
            for position, cited_by in selected
            for chunk in [index.chunks[position]]
        ]
        revision = self._revocations.version
        provenance = RetrievalProvenance(
            index_version=f"{index.name}+{revision}" if revision else index.name,
            revocation_version=revision,
            as_of_date=day.isoformat(),
            filters_applied="; ".join(filters),
            embedding_model=self._embedder.model_id,
            rerank_model=self._reranker.model_id if rerank else f"none (RRF k={RRF_K} only)",
            searchable_passages=len(allowed),
            bm25_candidates=len(ranking.keyword),
            vector_candidates=len(ranking.vector),
            fused_candidates=len(ranking.fused),
            document_ids=tuple(dict.fromkeys(passage.document_id for passage in passages)),
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
        if not passages:
            return RetrievalResult(
                status="no_data",
                notes=notes,
                provenance=provenance,
                message=(
                    "No passage in the documents you can access matches this question"
                    + (f" for {day.isoformat()}." if request.as_of_date else ".")
                ),
            )
        return RetrievalResult(status="ok", passages=passages, notes=notes, provenance=provenance)
