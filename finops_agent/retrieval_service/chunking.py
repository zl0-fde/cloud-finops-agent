"""Splits a document into passages for the index.

A passage follows the document's own structure: one section is one passage when
it fits. A section longer than the limit is cut into pieces of about 500 tokens
that overlap by about 50, so a rule and its exception are less likely to be
separated. A table that is cut keeps its header row in every piece.

A record (one row of a catalogue or matrix sheet) is its own passage, written as
"field: value" lines, so a question about one instance type or one approval
band finds that row and not a window of neighbouring rows.

Token counts are an estimate (see ``approx_token_count``); no tokenizer is
downloaded.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date

from finops_agent.retrieval_service.documents import Block, SourceDocument
from finops_agent.retrieval_service.text import approx_token_count, sentences

MAX_TOKENS = 500
OVERLAP_TOKENS = 50
REQUIRED_METADATA = (
    "chunk_id",
    "document_id",
    "version",
    "title",
    "doc_type",
    "business_units",
    "cloud_provider",
    "content_hash",
    "text",
)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    document_id: str
    version: str
    title: str
    doc_type: str
    section_path: tuple[str, ...]
    page: int | None
    business_units: tuple[str, ...]
    cloud_provider: str
    effective_from: date | None
    effective_to: date | None
    access_roles: tuple[str, ...]
    source_uri: str
    document_hash: str
    content_hash: str
    text: str
    token_count: int
    source_format: str = "markdown"

    @property
    def index_text(self) -> str:
        """What is indexed: the passage with its document id, title and section as context."""
        heading = f"{self.document_id} {self.title}"
        return "\n".join([heading, " > ".join(self.section_path), self.text])

    @property
    def citation(self) -> str:
        return f"{self.document_id} v{self.version}"


@dataclass(frozen=True)
class _Unit:
    text: str
    tokens: int
    table_header: str | None = None
    page: int | None = None


def _row(cells: tuple[str, ...]) -> str:
    return " | ".join(cells)


def _split_long(text: str, limit: int) -> list[str]:
    """Cut one over-long paragraph at sentence ends, and at words if it must."""
    pieces: list[str] = []
    current: list[str] = []
    for sentence in sentences(text) or [text]:
        if approx_token_count(sentence) > limit:
            if current:
                pieces.append(" ".join(current))
                current = []
            words = sentence.split()
            window: list[str] = []
            for word in words:
                if window and approx_token_count(" ".join([*window, word])) > limit:
                    pieces.append(" ".join(window))
                    window = []
                window.append(word)
            if window:
                pieces.append(" ".join(window))
            continue
        if current and approx_token_count(" ".join([*current, sentence])) > limit:
            pieces.append(" ".join(current))
            current = []
        current.append(sentence)
    if current:
        pieces.append(" ".join(current))
    return pieces


def _units(blocks: list[Block], limit: int) -> list[_Unit]:
    units: list[_Unit] = []
    for block in blocks:
        if block.kind == "table":
            header = _row(block.rows[0])
            for cells in block.rows[1:] or block.rows[:1]:
                text = _row(cells)
                units.append(_Unit(text, approx_token_count(text), header, block.page))
            continue
        text = f"- {block.text}" if block.kind == "list_item" else block.text
        for piece in _split_long(text, limit) if approx_token_count(text) > limit else [text]:
            units.append(_Unit(piece, approx_token_count(piece), None, block.page))
    return units


def _tail(text: str, tokens: int) -> str:
    """The last words of a piece, about ``tokens`` long, to open the next piece."""
    kept: list[str] = []
    for word in reversed(text.split()):
        kept.append(word)
        if approx_token_count(" ".join(kept)) >= tokens:
            break
    return " ".join(reversed(kept))


def _pack(units: list[_Unit], max_tokens: int, overlap_tokens: int) -> list[tuple[str, int | None]]:
    """Group units into pieces under the limit. Returns each piece with its first page."""
    pieces: list[tuple[str, int | None]] = []
    lines: list[str] = []
    used = 0
    header_shown: str | None = None
    page: int | None = None

    def close() -> str:
        text = "\n".join(lines)
        pieces.append((text, page))
        return text

    for unit in units:
        header_cost = (
            approx_token_count(unit.table_header)
            if unit.table_header and unit.table_header != header_shown
            else 0
        )
        if lines and used + header_cost + unit.tokens > max_tokens:
            previous = close()
            lines, used, header_shown, page = [], 0, None, None
            if overlap_tokens and unit.table_header is None:
                carried = _tail(previous, overlap_tokens)
                # The overlap is dropped when it would push the next piece over the limit.
                if approx_token_count(carried) + unit.tokens <= max_tokens:
                    lines.append(carried)
                    used = approx_token_count(carried)
            header_cost = approx_token_count(unit.table_header) if unit.table_header else 0
        if page is None:
            page = unit.page
        if unit.table_header and unit.table_header != header_shown:
            lines.append(unit.table_header)
            header_shown = unit.table_header
            used += header_cost
        elif unit.table_header is None:
            header_shown = None
        lines.append(unit.text)
        used += unit.tokens
    if lines:
        close()
    return pieces


def record_text(header: tuple[str, ...], cells: tuple[str, ...]) -> str:
    """One row as "field: value" lines, leaving out empty cells."""
    return "\n".join(
        f"{name or f'Column {position}'}: {value}"
        for position, (name, value) in enumerate(zip(header, cells, strict=False), start=1)
        if value
    )


_PROVIDER_HEADERS = {"provider", "cloud", "cloud provider", "platform"}


def _record_label(header: tuple[str, ...], cells: tuple[str, ...]) -> str:
    """The row's name for its section path: the first filled cell that is not the provider."""
    return next(
        (
            value
            for name, value in zip(header, cells, strict=False)
            if value and name.strip().lower() not in _PROVIDER_HEADERS
        ),
        "row",
    )


def chunk_document(
    document: SourceDocument,
    *,
    max_tokens: int = MAX_TOKENS,
    overlap_tokens: int = OVERLAP_TOKENS,
) -> list[Chunk]:
    if overlap_tokens >= max_tokens:
        raise ValueError("overlap_tokens must be smaller than max_tokens")
    # Group blocks by the heading path they sit under.
    sections: list[tuple[tuple[str, ...], list[Block]]] = []
    path: list[tuple[int, str]] = []
    for block in document.blocks:
        if block.kind == "heading":
            while path and path[-1][0] >= block.level:
                path.pop()
            if not (block.level == 1 and block.text.strip() == document.title):
                path.append((block.level, block.text))
            sections.append((tuple(text for _, text in path), []))
        else:
            if not sections:
                sections.append(((), []))
            sections[-1][1].append(block)

    chunks: list[Chunk] = []
    body_limit = max_tokens - overlap_tokens

    def add(text: str, path: tuple[str, ...], page: int | None, provider: str | None) -> None:
        ordinal = len(chunks) + 1
        chunks.append(
            Chunk(
                chunk_id=f"{document.document_id}@{document.version}#{ordinal:03d}",
                document_id=document.document_id,
                version=document.version,
                title=document.title,
                doc_type=document.doc_type,
                section_path=path,
                page=page,
                business_units=document.business_units,
                cloud_provider=provider or document.cloud_provider,
                effective_from=document.effective_from,
                effective_to=document.effective_to,
                access_roles=document.access_roles,
                source_uri=document.source_uri,
                document_hash=document.content_hash,
                content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                text=text,
                token_count=approx_token_count(text),
                source_format=document.source_format,
            )
        )

    def pack_run(run: list[Block], path: tuple[str, ...]) -> None:
        for text, page in _pack(_units(run, body_limit), max_tokens, overlap_tokens):
            add(text, path, page, None)
        run.clear()

    for section_path, blocks in sections:
        if not blocks:
            continue
        # Text runs are packed into windows; each record stays a passage of its own.
        run: list[Block] = []
        for block in blocks:
            if block.kind != "record":
                run.append(block)
                continue
            pack_run(run, section_path)
            header, cells = block.rows[0], block.rows[1]
            text = record_text(header, cells)
            record_path = (*section_path, _record_label(header, cells))
            too_long = approx_token_count(text) > body_limit
            for piece in _split_long(text, body_limit) if too_long else [text]:
                add(piece, record_path, block.page, block.cloud_provider)
        pack_run(run, section_path)
    return chunks
