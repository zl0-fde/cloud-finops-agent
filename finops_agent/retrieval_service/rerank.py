"""Reranking: score a question and a passage together.

Fusion only looks at ranks. A reranker reads the question and each candidate
passage as a pair and scores how well the passage answers the question.

``LexicalReranker`` is the local stand-in for the cross-encoder model. It is a
fixed scoring rule, not a trained model: how much of the question the passage
covers, whether the matched words sit close together and in the same order, and
whether the section heading is on topic. The hosted reranker (a cross-encoder
of about 150 MB) is not downloaded or run in this environment.
"""

from __future__ import annotations

import math
from typing import Protocol

from finops_agent.retrieval_service.text import terms


class Reranker(Protocol):
    model_id: str

    def score(self, query: str, passages: list[str]) -> list[float]: ...


def _stem(term: str) -> str:
    """A crude stem so "approve" matches "approval" and "deleting" matches "deleted":
    the first five letters."""
    return term if term[:1].isdigit() or "-" in term else term[:5]


class LexicalReranker:
    """Version 3 weights each question word by how rare it is among the candidates
    (1 + IDF), so a distinctive word such as an abbreviation counts for more than a
    common one such as "standard".

    Those weights depend on the candidate set, so the scores of two questions are
    not on one scale. Whether anything matches at all is therefore decided on a
    second score with equal word weights (``match_scores``), which is the score
    version 2 used and the one ``MIN_RERANK_SCORE`` is calibrated for.
    """

    model_id = "local-lexical-reranker-3"

    def score(self, query: str, passages: list[str]) -> list[float]:
        return self.score_with_match(query, passages)[0]

    def match_scores(self, query: str, passages: list[str]) -> list[float]:
        return self.score_with_match(query, passages)[1]

    def score_with_match(self, query: str, passages: list[str]) -> tuple[list[float], list[float]]:
        """Ranking scores (IDF-weighted) and match scores (equal weights)."""
        wanted = list(dict.fromkeys(_stem(term) for term in terms(query)))
        if not wanted:
            zeros = [0.0 for _ in passages]
            return zeros, list(zeros)
        pairs = set(zip(wanted, wanted[1:], strict=False))
        split = [passage.partition("\n\n") for passage in passages]
        stem_sets = [
            {_stem(term) for term in terms(heading + " " + body)} for heading, _, body in split
        ]
        total = len(passages)
        weight = {}
        for stem in wanted:
            frequency = sum(stem in found for found in stem_sets)
            weight[stem] = 1.0 + math.log(1 + (total - frequency + 0.5) / (frequency + 0.5))
        all_weight = sum(weight.values())
        ranked: list[float] = []
        matched: list[float] = []
        for passage, (heading, _, body) in zip(passages, split, strict=True):
            stems = [_stem(term) for term in terms(body or passage)]
            positions: dict[str, list[int]] = {}
            for position, stem in enumerate(stems):
                if stem in wanted:
                    positions.setdefault(stem, []).append(position)
            # Adjacent question words that are also adjacent in the passage.
            adjacent = sum(
                1
                for first, second in pairs
                if any(place + 1 in positions.get(second, ()) for place in positions.get(first, ()))
            )
            phrase = adjacent / len(pairs) if pairs else 0.0
            # The share of the passage near its matches: a focused passage beats a long one
            # that mentions the words in passing.
            hits = sorted(place for places in positions.values() for place in places)
            density = min(1.0, len(hits) / (len(stems) ** 0.5 * 3)) if stems else 0.0
            heading_stems = {_stem(term) for term in terms(heading)} if body else set()
            on_heading = heading_stems & set(wanted)
            rest = 0.2 * phrase + 0.1 * density
            weighted = sum(weight[stem] for stem in positions) / all_weight
            weighted_topic = sum(weight[stem] for stem in on_heading) / all_weight
            ranked.append(round(0.55 * weighted + rest + 0.15 * weighted_topic, 6))
            plain = len(positions) / len(wanted)
            plain_topic = len(on_heading) / len(wanted)
            matched.append(round(0.55 * plain + rest + 0.15 * plain_topic, 6))
        return ranked, matched
