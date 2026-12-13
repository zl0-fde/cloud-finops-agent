"""Tokenising shared by the keyword index, the stand-in embedder and the reranker."""

from __future__ import annotations

import math
import re

_TERM = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_PIECE = re.compile(r"\w+|[^\w\s]")
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")

STOPWORDS = frozenset(
    """a an and are as at be been but by can do does for from has have how i if in into is it
    its may must of on or our shall should so than that the their them then there these they this
    to was we were what when where which who whom will with would you your""".split()
)


def normalise(term: str) -> str:
    """Fold simple plurals, so "plans" and "plan" are the same keyword."""
    if len(term) > 4 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 3 and term.endswith("s") and not term.endswith(("ss", "us", "is")):
        return term[:-1]
    return term


def terms(text: str, *, keep_stopwords: bool = False) -> list[str]:
    """Lower-case keywords. Codes such as "POL-FIN-003" stay whole and are also split."""
    found: list[str] = []
    for match in _TERM.finditer(text.lower()):
        token = match.group(0)
        parts = re.split(r"[-_]", token)
        candidates = [token, *parts] if len(parts) > 1 else [token]
        for candidate in candidates:
            if keep_stopwords or candidate not in STOPWORDS:
                found.append(normalise(candidate))
    return found


def approx_token_count(text: str) -> int:
    """A deterministic estimate of model tokens, with no tokenizer download.

    Each word or punctuation mark counts as one token, and a long word counts
    one more for every further six characters. On English prose this lands
    close to a subword tokenizer; it is an estimate, not an exact count.
    """
    return sum(max(1, math.ceil(len(piece) / 6)) for piece in _PIECE.findall(text))


def sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]
