"""Checks a written policy answer against the passages it was written from.

An answer about a policy passes only if:

- it cites at least one document, as ``[DOCUMENT-ID vVERSION]``;
- every cited document and version is among the retrieved passages, so the
  answer cannot quote a superseded version or a document that was not found;
- every number in it (amounts, percentages, day counts, clock times, dates)
  appears in a cited passage or in that passage's effective dates.

The check does not judge whether the answer reads the passage correctly. It
stops answers that have no source, the wrong source, or invented figures.
"""

from __future__ import annotations

import re
from typing import Any

from finops_agent.checks.evidence import ValidationReport, Violation, validate_answer

_CITATION = re.compile(r"\[([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+) v([0-9][\w.-]*)\]")
_BARE_CITATION = re.compile(r"\[([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\]")
_BRACKETED = re.compile(r"\[[^\]]*\]")
_NUMBER = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}|\d[\d,]*(?:\.\d+)?")
_EXCERPT_CHARS = 320
_DOCUMENT_REFERENCE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+(?:\s+v\d[\w.-]*)?")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_KEYS = ("effective_from", "effective_to")


def _numbers(text: str) -> set[str]:
    found: set[str] = set()
    for match in _NUMBER.finditer(text):
        token = match.group(0)
        found.add(token if "-" in token or ":" in token else token.replace(",", "").rstrip("."))
    return found


def cited_documents(text: str) -> list[tuple[str, str]]:
    return list(dict.fromkeys(_CITATION.findall(text)))


# The knowledge service's note for a version left out because it was revoked:
# "POL-FIN-003 v2.0 was revoked on 2026-11-29 and is not used (reason)."
_REVOKED_NOTE = re.compile(
    r"([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+) v(\S+) was revoked on (\d{4}-\d{2}-\d{2})"
)


def revocation_notes(notes: list[str] | tuple[str, ...]) -> list[str]:
    """The search notes that say a document version was revoked."""
    return [note for note in notes if _REVOKED_NOTE.search(note)]


def _revocations_disclosed(text: str, notes: list[str] | tuple[str, ...]) -> list[Violation]:
    """A revoked version that would have answered the question must be named as revoked.

    Otherwise the reader cannot tell "the rule changed" from "there is no rule".
    """
    violations = []
    lowered = text.lower()
    for note in revocation_notes(notes):
        match = _REVOKED_NOTE.search(note)
        assert match is not None
        document_id, version, _ = match.groups()
        if document_id not in text or "revoked" not in lowered:
            violations.append(
                Violation(
                    "revocation_not_disclosed",
                    f"Say that {document_id} v{version} was revoked and is not used: {note}",
                )
            )
    return violations


def validate_policy_answer(
    text: str,
    *,
    passages: list[dict[str, Any]],
    as_of_date: str = "",
    check_figures: bool = True,
    require_citation: bool = True,
    notes: list[str] | tuple[str, ...] = (),
) -> ValidationReport:
    """``check_figures=False`` when the figures are checked against facts instead.

    ``notes`` are the search notes; a revoked version named there must be
    disclosed in the answer, and its revocation date may be quoted.
    """
    violations: list[Violation] = _revocations_disclosed(text, notes)
    retrieved: dict[str, set[str]] = {}
    for passage in passages:
        retrieved.setdefault(passage["document_id"], set()).add(passage["version"])

    cited = cited_documents(text)
    for document_id in dict.fromkeys(_BARE_CITATION.findall(text)):
        violations.append(
            Violation("version_not_stated", f"{document_id} is cited without its version")
        )
    if not cited and require_citation:
        violations.append(Violation("no_document_cited", "The answer cites no document"))
    for document_id, version in cited:
        if document_id not in retrieved:
            violations.append(
                Violation("unknown_document_cited", f"{document_id} was not retrieved")
            )
        elif version not in retrieved[document_id]:
            violations.append(
                Violation(
                    "wrong_version_cited",
                    f"{document_id} v{version} was not retrieved; the version found is "
                    f"{', '.join(sorted(retrieved[document_id]))}",
                )
            )

    if not check_figures:
        return ValidationReport(tuple(violations))
    allowed = {as_of_date} if as_of_date else set()
    for note in revocation_notes(notes):
        allowed |= _numbers(note)
    for passage in passages:
        if (passage["document_id"], passage["version"]) not in cited:
            continue
        allowed |= _numbers(passage["text"])
        allowed |= _numbers(" ".join(passage.get("section_path") or ()))
        allowed |= _numbers(passage.get("title") or "")
        allowed |= {str(passage.get(key) or "") for key in ("effective_from", "effective_to")}
    # The parts of those dates are not invented either: "in June 2025" for a question
    # about 2025-06-30 (a real-model answer was failed for writing the year).
    for day in [as_of_date, *(str(p.get(k) or "") for p in passages for k in _DATE_KEYS)]:
        if _ISO_DATE.fullmatch(day):
            allowed |= {day[:4], day[:7], day[5:7], day[8:10]}
    # Document ids and versions carry digits too, bracketed or not:
    # "MTX-FIN-050 v2026.2" written in the text is a reference, not a figure.
    body = _DOCUMENT_REFERENCE.sub(" ", _BRACKETED.sub(" ", text))
    for number in sorted(_numbers(body) - allowed):
        violations.append(
            Violation("figure_not_in_cited_passages", f"{number} is not in a cited passage")
        )
    return ValidationReport(tuple(violations))


def passages_listing(passages: list[dict[str, Any]], limit: int = 3) -> str:
    """The passages themselves, for when no written answer passed the check."""
    lines: list[str] = []
    for passage in passages[:limit]:
        section = " > ".join(passage.get("section_path") or ()) or "document"
        excerpt = " ".join(passage["text"].split())
        if len(excerpt) > _EXCERPT_CHARS:
            excerpt = excerpt[:_EXCERPT_CHARS].rsplit(" ", 1)[0] + " ..."
        lines.append(f'- {passage["title"]}, "{section}" [{passage["citation"]}]: {excerpt}')
    return "\n".join(lines)


_SECTIONS = ("Confirmed facts:", "Likely causes:", "To confirm:")


def validate_combined_answer(
    text: str,
    *,
    evidence: dict[str, Any],
    cost_basis: str,
    periods: tuple[str, ...],
    assessments: list[dict[str, Any]],
) -> ValidationReport:
    """Checks an answer that combines a cost change, candidates and policy citations.

    Figures are checked against facts, document citations against the retrieved
    passages, and every candidate must appear with the verdict the rules gave it.
    """

    violations = list(
        validate_answer(text, evidence=evidence, cost_basis=cost_basis, periods=periods).violations
    )
    violations += validate_policy_answer(
        text,
        passages=evidence.get("passages", []),
        check_figures=False,
        require_citation=False,
    ).violations
    for section in _SECTIONS:
        if section not in text:
            violations.append(Violation("section_missing", section))
    lines = text.splitlines()
    for item in assessments:
        mentions = [line for line in lines if item["recommendation_id"] in line]
        if not mentions:
            violations.append(Violation("candidate_not_reported", item["recommendation_id"]))
        elif not any(item["verdict_label"] in line for line in mentions):
            violations.append(
                Violation(
                    "verdict_not_stated",
                    f"{item['recommendation_id']} must be reported as {item['verdict_label']!r}",
                )
            )
    return ValidationReport(tuple(violations))
