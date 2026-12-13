"""The search index and its versions.

Locally this stands in for the hosted search cluster: each ``KnowledgeIndex``
is one immutable index holding passages, their vectors and keyword statistics.
``IndexRegistry`` keeps several indexes and an alias. Searches go through the
alias, so a new index can be built and checked next to the live one and takes
over only when the alias is switched. The previous index stays for rollback.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np

from finops_agent.retrieval_service.chunking import Chunk
from finops_agent.retrieval_service.text import terms

CURRENT_ALIAS = "current"
RRF_K = 60


class Bm25:
    """Okapi BM25 over passage keywords."""

    def __init__(self, documents: list[list[str]], k1: float = 1.2, b: float = 0.75) -> None:
        self._k1, self._b = k1, b
        self._counts = [Counter(tokens) for tokens in documents]
        self._lengths = [len(tokens) for tokens in documents]
        self._average = (sum(self._lengths) / len(documents)) if documents else 0.0
        frequency: Counter[str] = Counter()
        for counts in self._counts:
            frequency.update(counts.keys())
        total = len(documents)
        self._idf = {
            term: math.log(1 + (total - count + 0.5) / (count + 0.5))
            for term, count in frequency.items()
        }

    def score(self, query_terms: list[str], position: int) -> float:
        counts, length = self._counts[position], self._lengths[position]
        norm = self._k1 * (1 - self._b + self._b * length / self._average) if self._average else 0
        score = 0.0
        for term in dict.fromkeys(query_terms):
            hits = counts.get(term, 0)
            if hits:
                score += self._idf[term] * hits * (self._k1 + 1) / (hits + norm)
        return score


@dataclass(frozen=True)
class KnowledgeIndex:
    name: str
    embedding_model: str
    chunks: tuple[Chunk, ...]
    vectors: np.ndarray
    bm25: Bm25 = field(repr=False, compare=False)

    @classmethod
    def build(
        cls, name: str, embedding_model: str, chunks: list[Chunk], vectors: np.ndarray
    ) -> KnowledgeIndex:
        if len(chunks) != len(vectors):
            raise ValueError("Each passage needs exactly one vector")
        keyword = Bm25([terms(chunk.index_text) for chunk in chunks])
        return cls(name, embedding_model, tuple(chunks), vectors, keyword)

    def manifest(self) -> dict[tuple[str, str], str]:
        """Document version to content hash: what this index was built from."""
        return {(chunk.document_id, chunk.version): chunk.document_hash for chunk in self.chunks}

    def positions_of(self, key: tuple[str, str]) -> list[int]:
        return [
            position
            for position, chunk in enumerate(self.chunks)
            if (chunk.document_id, chunk.version) == key
        ]

    def keyword_ranking(self, query: str, allowed: list[int], limit: int) -> list[int]:
        """Positions of the best keyword matches among the allowed passages."""
        query_terms = terms(query)
        scored = [(self.bm25.score(query_terms, position), position) for position in allowed]
        ranked = sorted(
            (item for item in scored if item[0] > 0), key=lambda item: (-item[0], item[1])
        )
        return [position for _, position in ranked[:limit]]

    def vector_ranking(self, query_vector: np.ndarray, allowed: list[int], limit: int) -> list[int]:
        """Positions of the nearest passages by cosine similarity (vectors are unit length)."""
        if not allowed:
            return []
        similarity = self.vectors[allowed] @ query_vector
        ranked = sorted(
            ((float(value), position) for value, position in zip(similarity, allowed, strict=True)),
            key=lambda item: (-item[0], item[1]),
        )
        return [position for value, position in ranked[:limit] if value > 0]


def reciprocal_rank_fusion(
    rankings: Iterable[list[int]], *, k: int = RRF_K, limit: int | None = None
) -> list[tuple[int, float]]:
    """Merge ranked lists by rank, not by score.

    Each list adds 1 / (k + rank) to an item's score. Keyword and vector scores
    are on different scales, so their ranks are combined instead of the scores.
    """
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    fused = sorted(scores.items(), key=lambda entry: (-entry[1], entry[0]))
    return fused[:limit] if limit else fused


@dataclass(frozen=True)
class HybridRanking:
    keyword: list[int]
    vector: list[int]
    fused: list[tuple[int, float]]
    # Rank of a position in its keyword and vector list (within its source group).
    keyword_rank: dict[int, int] = field(default_factory=dict)
    vector_rank: dict[int, int] = field(default_factory=dict)


# Source groups. Each group gets its own candidates, so the many passages of a long
# vendor guide cannot crowd the one clause of an internal policy out of the pool.
POLICY_TEXT, RECORDS, REFERENCE = 0, 1, 2
REFERENCE_TYPES = frozenset({"vendor_reference", "finops_framework", "healthcare_governance"})
SOURCE_GROUPS = {POLICY_TEXT: "internal text", RECORDS: "internal records", REFERENCE: "public"}
PER_DOCUMENT_LIMIT = 2


def source_group(chunk: Chunk) -> int:
    if chunk.doc_type in REFERENCE_TYPES:
        return REFERENCE
    if chunk.source_format == "xlsx":
        return RECORDS
    return POLICY_TEXT


def hybrid_ranking(
    index: KnowledgeIndex,
    query: str,
    query_vector: np.ndarray,
    allowed: list[int],
    *,
    per_retriever: int = 20,
    limit: int = 20,
) -> HybridRanking:
    """Keyword and vector search over the allowed passages, fused by rank."""
    keyword = index.keyword_ranking(query, allowed, per_retriever)
    vector = index.vector_ranking(query_vector, allowed, per_retriever)
    return HybridRanking(
        keyword,
        vector,
        reciprocal_rank_fusion([keyword, vector], limit=limit),
        {position: rank for rank, position in enumerate(keyword, start=1)},
        {position: rank for rank, position in enumerate(vector, start=1)},
    )


def grouped_hybrid_ranking(
    index: KnowledgeIndex,
    query: str,
    query_vector: np.ndarray,
    allowed: list[int],
    *,
    per_retriever: int = 20,
    limit: int = 20,
) -> HybridRanking:
    """Hybrid ranking run separately in each source group, then merged by RRF score.

    Ranks are comparable across groups because RRF scores depend on rank only.
    Equal scores put internal text first, then records, then public pages.
    """
    groups: dict[int, list[int]] = {}
    for position in allowed:
        groups.setdefault(source_group(index.chunks[position]), []).append(position)
    keyword: list[int] = []
    vector: list[int] = []
    fused: list[tuple[int, float]] = []
    keyword_rank: dict[int, int] = {}
    vector_rank: dict[int, int] = {}
    for group in sorted(groups):
        ranking = hybrid_ranking(
            index, query, query_vector, groups[group], per_retriever=per_retriever, limit=limit
        )
        keyword += ranking.keyword
        vector += ranking.vector
        fused += ranking.fused
        keyword_rank.update(ranking.keyword_rank)
        vector_rank.update(ranking.vector_rank)
    fused.sort(key=lambda entry: (-entry[1], source_group(index.chunks[entry[0]]), entry[0]))
    return HybridRanking(keyword, vector, fused, keyword_rank, vector_rank)


def diverse_top(
    index: KnowledgeIndex,
    order: list[int],
    top_k: int,
    *,
    eligible: set[int] | None = None,
    per_document: int = PER_DOCUMENT_LIMIT,
) -> list[int]:
    """The top ``top_k`` of a ranked list, covering each source group and many documents.

    1. The best eligible passage of each source group is taken.
    2. The rest is filled in rank order, with at most ``per_document`` passages
       of one document version.
    3. If that leaves slots empty, they are filled in rank order without the cap.
    The result keeps the order of ``order``.
    """
    chosen: list[int] = []
    per_key: dict[tuple[str, str], int] = {}

    def take(position: int) -> None:
        chunk = index.chunks[position]
        key = (chunk.document_id, chunk.version)
        per_key[key] = per_key.get(key, 0) + 1
        chosen.append(position)

    groups_seen: set[int] = set()
    for position in order:
        if len(chosen) >= top_k:
            break
        group = source_group(index.chunks[position])
        if group not in groups_seen and (eligible is None or position in eligible):
            groups_seen.add(group)
            take(position)
    for capped in (True, False):
        for position in order:
            if len(chosen) >= top_k:
                break
            if position in chosen:
                continue
            chunk = index.chunks[position]
            if capped and per_key.get((chunk.document_id, chunk.version), 0) >= per_document:
                continue
            take(position)
    rank = {position: place for place, position in enumerate(order)}
    return sorted(chosen, key=rank.__getitem__)


# "POL-FIN-003 v2.0 section 3", "POL-OPS-004 sections 2 and 3", "SOP-FIN-011 section 4".
_CITED_CLAUSE = re.compile(
    r"\b([A-Z]{2,4}-[A-Z]{2,4}-\d{3})(?:\s+v(\d+(?:\.\d+)?))?\s+sections?\s+(\d+)"
)
MAX_EXPANDED = 2


def cited_clauses(text: str) -> list[tuple[str, str | None, str]]:
    """(document id, version or None, section number) of each clause a passage cites."""
    return [(match[1], match[2], match[3]) for match in _CITED_CLAUSE.finditer(text)]


def _section_number(chunk: Chunk) -> str:
    return chunk.section_path[0].split(".", 1)[0].strip() if chunk.section_path else ""


def expand_references(
    index: KnowledgeIndex,
    top: list[int],
    allowed: set[int],
    top_k: int,
    *,
    max_added: int = MAX_EXPANDED,
) -> list[tuple[int, int | None]]:
    """Add the governing clauses that the top passages cite.

    A procedure or a matrix row often restates a policy clause and names it
    ("Source: POL-FIN-003 v2.0 section 3"). The cited clause is placed right
    after the passage that cites it, so the answer can rely on the policy itself.
    Only passages in ``allowed`` (readable by the caller, in force on the date)
    are added. If the cited version is not in force, the version that is in
    force is used. The list is then cut back to ``top_k``, dropping the lowest
    ranked passages that were not added. Returns (position, cited-by position).
    """
    present = set(top)
    by_document: dict[str, list[int]] = {}
    for position in allowed:
        by_document.setdefault(index.chunks[position].document_id, []).append(position)
    added: dict[int, int] = {}
    for source in top:
        if len(added) >= max_added:
            break
        chunk = index.chunks[source]
        for document_id, version, section in cited_clauses(chunk.text):
            if len(added) >= max_added:
                break
            if document_id == chunk.document_id:
                continue
            candidates = sorted(
                position
                for position in by_document.get(document_id, [])
                if _section_number(index.chunks[position]) == section
            )
            exact = [p for p in candidates if version and index.chunks[p].version == version]
            chosen = (exact or candidates)[:1]
            if not chosen:
                continue
            target = chosen[0]
            already = any(
                index.chunks[p].document_id == document_id
                and _section_number(index.chunks[p]) == section
                for p in present
            )
            if already or target in added:
                continue
            added[target] = source
            present.add(target)
    if not added:
        return [(position, None) for position in top]
    result: list[tuple[int, int | None]] = []
    for position in top:
        result.append((position, None))
        result += [(target, source) for target, source in added.items() if source == position]
    while len(result) > top_k:
        drop = next((i for i in range(len(result) - 1, -1, -1) if result[i][1] is None), None)
        if drop is None:
            break
        result.pop(drop)
    return result


class UnknownIndex(KeyError):
    pass


class IndexRegistry:
    """Named indexes and the aliases that point at them."""

    def __init__(self, keep: int = 3) -> None:
        self._indexes: dict[str, KnowledgeIndex] = {}
        self._aliases: dict[str, str] = {}
        self._history: dict[str, list[str]] = {}
        self._keep = keep
        self._sequence = 0

    def next_name(self, prefix: str = "finops-kb") -> str:
        self._sequence += 1
        return f"{prefix}-{self._sequence:04d}"

    def add(self, index: KnowledgeIndex) -> None:
        if index.name in self._indexes:
            raise ValueError(f"Index {index.name} already exists")
        self._indexes[index.name] = index

    def get(self, name: str) -> KnowledgeIndex:
        try:
            return self._indexes[name]
        except KeyError as exc:
            raise UnknownIndex(name) from exc

    def names(self) -> list[str]:
        return sorted(self._indexes)

    def alias_target(self, alias: str = CURRENT_ALIAS) -> str | None:
        return self._aliases.get(alias)

    def resolve(self, alias: str = CURRENT_ALIAS) -> KnowledgeIndex | None:
        name = self._aliases.get(alias)
        return self._indexes[name] if name else None

    def switch_alias(self, name: str, alias: str = CURRENT_ALIAS) -> str | None:
        """Point the alias at another index. Returns the name it pointed at before."""
        self.get(name)
        previous = self._aliases.get(alias)
        self._aliases[alias] = name
        history = self._history.setdefault(alias, [])
        history.append(name)
        # Older indexes are dropped; the live one and its predecessors are kept.
        retained = set(history[-self._keep :]) | set(self._aliases.values())
        for stale in [item for item in history if item not in retained]:
            self._indexes.pop(stale, None)
        self._history[alias] = [item for item in history if item in retained]
        return previous

    def rollback(self, alias: str = CURRENT_ALIAS) -> str:
        """Point the alias back at the index it served before the last switch."""
        history = self._history.get(alias, [])
        if len(history) < 2:
            raise UnknownIndex("No earlier index to roll back to")
        history.pop()
        self._aliases[alias] = history[-1]
        return history[-1]

    def discard(self, name: str) -> None:
        """Remove an index that is not serving any alias, such as a rejected candidate."""
        if name in self._aliases.values():
            raise ValueError(f"Index {name} is live")
        self._indexes.pop(name, None)
