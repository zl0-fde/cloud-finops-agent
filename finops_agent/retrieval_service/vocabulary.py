"""Words that mean the same thing, and questions about what the rules allow.

The keyword index, the stand-in embedder and the stand-in reranker compare
words, so "Who signs off on a Reserved Instance?" misses a matrix row that says
"Approver" and "RI". Two deterministic rewrites close that gap:

- Abbreviations come from the glossary in the index itself (records with
  "Term: RI" and "Expansion: Reserved Instance"), so there is no second list to
  keep in step. Only short upper-case terms count as abbreviations.
- A small fixed list of governance verbs: "sign off", "authorise" and their
  forms mean "approve"; "skip", "waive" and "bypass" mean "without".

``canonical`` rewrites a text to one form (expansions become their abbreviation,
sign-off verbs become "approve"); it is applied to the question and to every
candidate before reranking, so both sides use the same words. ``expand`` adds
the rewritten question to the original one for keyword and vector recall,
because the stored passages cannot be rewritten without rebuilding the index.

``is_governance_question`` marks questions about what the rules require or allow
(who approves, may we, can we skip). For those, internal documents are put
before public vendor pages: the vendor explains how a product works; whether
Meridian allows it is decided by Meridian's own policies.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from finops_agent.retrieval_service.chunking import Chunk

_ABBREVIATION = re.compile(r"^[A-Z][A-Z0-9+]{1,5}$")
_TERM = re.compile(r"^Term: (.+)$", re.M)
_EXPANSION = re.compile(r"^Expansion: (.+)$", re.M)

# Governance verbs that mean "approve" (the reranker stems "approve", "approval"
# and "approver" alike).
_APPROVE = re.compile(
    r"\b(?:sign(?:s|ed|ing)?[- ]?offs?|signoffs?|authori[sz](?:e|es|ed|ing|ation|ations))\b",
    re.I,
)
# "Can we skip approval?" is answered by a clause saying what may not go ahead
# "without approval".
_WITHOUT = re.compile(r"\b(?:skip(?:s|ped|ping)?|waiv(?:e|es|ed|ing)|bypass(?:es|ed|ing)?)\b", re.I)
_GOVERNANCE = re.compile(
    r"\b(?:approv\w*|allowed|permitted|permission|exceptions?|exempt\w*|skip\w*|waiv\w*"
    r"|thresholds?|may we|can we|are we allowed|must we|who (?:has|had|needs?) to)\b",
    re.I,
)


def is_governance_question(query: str) -> bool:
    return bool(_GOVERNANCE.search(_APPROVE.sub("approve", query)))


class Vocabulary:
    def __init__(self, pairs: Iterable[tuple[str, str]] = ()) -> None:
        self.pairs = sorted(
            {(abbreviation, expansion) for abbreviation, expansion in pairs},
            key=lambda pair: -len(pair[1]),  # longest expansion first
        )
        self._patterns = [
            (
                re.compile(r"\b" + r"\s+".join(map(re.escape, expansion.split())) + r"s?\b", re.I),
                abbreviation,
            )
            for abbreviation, expansion in self.pairs
        ]

    @classmethod
    def from_chunks(cls, chunks: Iterable[Chunk]) -> Vocabulary:
        """Abbreviations listed in glossary records (data dictionary rows)."""
        pairs = []
        for chunk in chunks:
            if chunk.doc_type != "data_dictionary" or chunk.source_format != "xlsx":
                continue
            term, expansion = _TERM.search(chunk.text), _EXPANSION.search(chunk.text)
            if not (term and expansion):
                continue
            abbreviation, words = term.group(1).strip(), expansion.group(1).strip()
            if _ABBREVIATION.match(abbreviation) and len(words.split()) > 1:
                pairs.append((abbreviation, words))
        return cls(pairs)

    def canonical(self, text: str) -> str:
        text = _APPROVE.sub("approve", text)
        text = _WITHOUT.sub("without", text)
        for pattern, abbreviation in self._patterns:
            text = pattern.sub(abbreviation, text)
        return text

    def expand(self, query: str) -> str:
        """The question plus its canonical form, and the expansions of any abbreviation."""
        canonical = self.canonical(query)
        extra = [canonical] if canonical != query else []
        for abbreviation, expansion in self.pairs:
            if re.search(rf"\b{re.escape(abbreviation)}\b", query):
                extra.append(expansion)
        return " ".join([query, *extra])
