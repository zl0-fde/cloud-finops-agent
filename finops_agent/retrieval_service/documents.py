"""Source documents and their parsers.

A parser turns a file into a ``SourceDocument``: metadata plus a flat list of
blocks (headings, paragraphs, list items, tables and records) in reading order.
Chunking works on blocks, so every format is handled the same way afterwards.

Formats: Markdown (wiki pages), HTML (public reference pages), PDF (policies and
vendor guides), Word (procedures) and Excel (catalogues and matrices).

- PDF: text per page with ``pypdf``. Headings come from the PDF outline
  (bookmarks) when it has one; lines repeated on most pages (running headers and
  page footers) are dropped. Every block keeps its page number. Scanned PDFs
  are out of scope: there is no OCR.
- Word: paragraphs and tables in document order with ``python-docx``. Heading
  styles become headings, list styles list items.
- Excel: one section per sheet with ``openpyxl``. A data sheet is read as
  records: each row becomes one ``record`` block with the header row, and is
  indexed as its own passage instead of being cut into a text window.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml

from finops_agent.contracts.retrieval import DOC_TYPES

BlockKind = Literal["heading", "paragraph", "list_item", "table", "record"]
ALL_UNITS = "ALL"


class DocumentError(ValueError):
    """A source file cannot be used: a missing or invalid header field."""


@dataclass(frozen=True)
class Block:
    kind: BlockKind
    text: str = ""
    level: int = 0  # headings only
    rows: tuple[tuple[str, ...], ...] = ()  # tables and records; the first row is the header
    page: int | None = None
    cloud_provider: str | None = None  # records only: the row's own provider, if it has one


@dataclass(frozen=True)
class SourceDocument:
    document_id: str
    version: str
    title: str
    doc_type: str
    blocks: tuple[Block, ...]
    effective_from: date | None = None
    effective_to: date | None = None
    business_units: tuple[str, ...] = (ALL_UNITS,)
    cloud_provider: str = "ALL"
    access_roles: tuple[str, ...] = ()  # empty: every authorised role
    source_uri: str = ""
    owner: str = ""
    source_format: str = "markdown"
    content_hash: str = field(default="", compare=False)

    @property
    def key(self) -> tuple[str, str]:
        return (self.document_id, self.version)

    def in_force_on(self, day: date) -> bool:
        if self.effective_from and day < self.effective_from:
            return False
        return not (self.effective_to and day > self.effective_to)


def _hash_document(metadata: dict[str, Any], blocks: tuple[Block, ...]) -> str:
    """Changes when the text or any metadata that affects retrieval changes."""
    body = [
        [block.kind, block.level, block.text, block.rows, block.page, block.cloud_provider]
        for block in blocks
    ]
    payload = json.dumps([metadata, body], sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_document(
    *, blocks: tuple[Block, ...], source_uri: str = "", **metadata: Any
) -> SourceDocument:
    """Validate header fields and build a document with its content hash."""
    missing = [
        name for name in ("document_id", "version", "title", "doc_type") if not metadata.get(name)
    ]
    if missing:
        raise DocumentError(f"{source_uri or 'document'}: missing {', '.join(missing)}")
    if metadata["doc_type"] not in DOC_TYPES:
        raise DocumentError(f"{source_uri}: unknown doc_type {metadata['doc_type']!r}")
    for name in ("effective_from", "effective_to"):
        value = metadata.get(name)
        if value is not None and not isinstance(value, date):
            try:
                metadata[name] = date.fromisoformat(str(value))
            except ValueError as exc:
                raise DocumentError(f"{source_uri}: {name} is not a date") from exc
    start, end = metadata.get("effective_from"), metadata.get("effective_to")
    if start and end and end < start:
        raise DocumentError(f"{source_uri}: effective_to is before effective_from")
    if not blocks:
        raise DocumentError(f"{source_uri}: no text")
    clean = {
        "document_id": str(metadata["document_id"]).strip(),
        "version": str(metadata["version"]).strip(),
        "title": str(metadata["title"]).strip(),
        "doc_type": metadata["doc_type"],
        "effective_from": start,
        "effective_to": end,
        "business_units": tuple(
            str(unit).upper() for unit in (metadata.get("business_units") or (ALL_UNITS,))
        ),
        "cloud_provider": str(metadata.get("cloud_provider") or "ALL").upper(),
        "access_roles": tuple(str(role) for role in (metadata.get("access_roles") or ())),
        "owner": str(metadata.get("owner") or ""),
        "source_format": str(metadata.get("source_format") or "markdown"),
    }
    return SourceDocument(
        blocks=blocks,
        source_uri=source_uri,
        content_hash=_hash_document(clean, blocks),
        **clean,
    )


# ---------------------------------------------------------------- Markdown

_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)


def _table_cells(line: str) -> tuple[str, ...]:
    return tuple(cell.strip() for cell in line.strip().strip("|").split("|"))


def parse_markdown(body: str) -> tuple[Block, ...]:
    blocks: list[Block] = []
    paragraph: list[str] = []
    table: list[tuple[str, ...]] = []

    def flush() -> None:
        if paragraph:
            blocks.append(Block("paragraph", " ".join(paragraph)))
            paragraph.clear()
        if table:
            blocks.append(Block("table", rows=tuple(table)))
            table.clear()

    for line in body.splitlines():
        if not line.strip():
            flush()
            continue
        heading = _HEADING.match(line)
        if heading:
            flush()
            blocks.append(Block("heading", heading.group(2), level=len(heading.group(1))))
            continue
        if line.lstrip().startswith("|"):
            if paragraph:
                flush()
            if not _TABLE_RULE.match(line):
                table.append(_table_cells(line))
            continue
        item = _LIST_ITEM.match(line)
        if item:
            flush()
            blocks.append(Block("list_item", item.group(1)))
            continue
        if table:
            flush()
        paragraph.append(line.strip())
    flush()
    return tuple(blocks)


def load_markdown_document(path: Path, text: str | None = None) -> SourceDocument:
    """A Markdown file with a YAML header between ``---`` lines."""
    raw = path.read_text(encoding="utf-8") if text is None else text
    header = _FRONT_MATTER.match(raw)
    if not header:
        raise DocumentError(f"{path.name}: no metadata header")
    metadata = yaml.safe_load(header.group(1)) or {}
    if not isinstance(metadata, dict):
        raise DocumentError(f"{path.name}: the metadata header is not a mapping")
    return make_document(
        blocks=parse_markdown(raw[header.end() :]), source_uri=f"corpus/{path.name}", **metadata
    )


def packaged_corpus() -> list[SourceDocument]:
    """The synthetic internal documents shipped with the package."""
    folder = resources.files("finops_agent.retrieval_service") / "corpus"
    documents = [
        load_markdown_document(Path(item.name), item.read_text(encoding="utf-8"))
        for item in sorted(folder.iterdir(), key=lambda entry: entry.name)
        if item.name.endswith(".md") and item.name != "README.md"
    ]
    return documents


# -------------------------------------------------------------------- HTML

_PUBLIC_DOC_TYPES = {
    "aws": ("vendor_reference", "AWS"),
    "azure": ("vendor_reference", "AZURE"),
    "finops-framework": ("finops_framework", "ALL"),
}
_MAIN_CONTAINERS = ("//main", "//*[@id='main-content']", "//*[@id='main-col-body']", "//article")
_SKIPPED_TAGS = ("script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg")
_BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "table", "pre", "dt", "dd"}


def _squash(text: str) -> str:
    return " ".join(text.split())


def parse_html(content: bytes | str) -> tuple[str, tuple[Block, ...]]:
    """Title and blocks of an HTML page, reading only its main content area."""
    import lxml.html

    page = lxml.html.fromstring(content)
    title = _squash(page.findtext(".//title") or "")
    root = next((found[0] for path in _MAIN_CONTAINERS if (found := page.xpath(path))), None)
    if root is None:
        bodies = page.xpath("//body")
        root = bodies[0] if bodies else page
    for tag in _SKIPPED_TAGS:
        for element in root.xpath(f".//{tag}"):
            element.drop_tree()

    blocks: list[Block] = []
    for element in root.iter():
        tag = element.tag if isinstance(element.tag, str) else ""
        if tag not in _BLOCK_TAGS:
            continue
        # Text inside a table or a list item is read once, with its container.
        if any(
            isinstance(parent.tag, str) and parent.tag in {"table", "li"}
            for parent in element.iterancestors()
        ):
            continue
        if tag == "table":
            rows = tuple(
                tuple(_squash(cell.text_content()) for cell in row.xpath("./th|./td"))
                for row in element.xpath(".//tr")
            )
            rows = tuple(row for row in rows if any(row))
            if rows:
                blocks.append(Block("table", rows=rows))
            continue
        text = _squash(element.text_content())
        if not text:
            continue
        if tag[0] == "h" and len(tag) == 2:
            blocks.append(Block("heading", text, level=int(tag[1])))
        elif tag == "li":
            blocks.append(Block("list_item", text))
        else:
            blocks.append(Block("paragraph", text))
    return title, tuple(blocks)


# --------------------------------------------------------------------- PDF

_BULLET = re.compile(r"^(?:[•▪●–*-]|\(?[a-z0-9]{1,3}[.)])\s+(.*\S)", re.I)
_PAGE_MARK = re.compile(r"\d+")
_EDGE_LINES = 2  # lines at the top and bottom of a page that may be header or footer
_LEADER = re.compile(r"(?:\.\s?){5,}")  # table-of-contents dot leaders


def _pdf_outline(reader: Any) -> dict[int, list[tuple[int, str]]]:
    """Outline entries by 1-based page: (level, title) in reading order."""
    found: dict[int, list[tuple[int, str]]] = {}

    def walk(items: list[Any], level: int) -> None:
        for item in items:
            if isinstance(item, list):
                walk(item, level + 1)
                continue
            try:
                page = reader.get_destination_page_number(item) + 1
            except Exception:  # an outline entry without a resolvable page
                continue
            title = _squash(str(getattr(item, "title", "") or ""))
            if title:
                found.setdefault(page, []).append((min(level, 6), title))

    try:
        walk(list(reader.outline), 1)
    except Exception:
        return {}
    return found


def _same_line(line: str, title: str) -> bool:
    a, b = _squash(line).lower(), _squash(title).lower()
    return a == b or (len(b) > 12 and a.startswith(b))


def _page_key(line: str) -> str:
    return _PAGE_MARK.sub("#", _squash(line))


class _Paragraph:
    """Collects the lines of one paragraph or list item of a PDF page."""

    def __init__(self, blocks: list[Block], page: int) -> None:
        self._blocks, self._page = blocks, page
        self._lines: list[str] = []
        self._bullet = False

    def add(self, line: str, *, bullet: bool = False) -> None:
        self._lines.append(line)
        self._bullet = self._bullet or bullet

    def flush(self) -> None:
        if self._lines:
            kind: BlockKind = "list_item" if self._bullet else "paragraph"
            self._blocks.append(Block(kind, " ".join(self._lines), page=self._page))
            self._lines = []
        self._bullet = False


def parse_pdf(content: bytes) -> tuple[str, tuple[Block, ...]]:
    """Title and blocks of a text PDF, page by page."""
    import io
    from collections import Counter

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    # NFKC folds ligatures such as "ﬁ" into plain letters, so keywords match.
    pages = [unicodedata.normalize("NFKC", page.extract_text() or "") for page in reader.pages]
    outline = _pdf_outline(reader)

    # Running headers and footers repeat on most pages ("Page 3 of 9" counts as one
    # line). Only the first and last lines of a page are candidates, so a sentence
    # that happens to recur in the body is kept.
    seen: Counter[str] = Counter()
    for text in pages:
        lines = [line for line in text.splitlines() if line.strip()]
        edges = lines[:_EDGE_LINES] + lines[-_EDGE_LINES:]
        seen.update({_page_key(line) for line in edges})
    threshold = max(2, int(len(pages) * 0.5))
    repeated = (
        {line for line, count in seen.items() if count >= threshold} if len(pages) > 1 else set()
    )

    blocks: list[Block] = []
    for number, text in enumerate(pages, start=1):
        raw = [line for line in text.splitlines() if line.strip()]
        edge = set(range(_EDGE_LINES)) | set(range(len(raw) - _EDGE_LINES, len(raw)))
        lines = [
            _squash(line)
            for place, line in enumerate(raw)
            if not (place in edge and _page_key(line) in repeated) and not _LEADER.search(line)
        ]
        pending = list(outline.get(number, []))
        widest = max((len(line) for line in lines), default=0)
        paragraph = _Paragraph(blocks, number)
        for line in lines:
            match = next((entry for entry in pending if _same_line(line, entry[1])), None)
            if match:
                paragraph.flush()
                # Entries skipped over in the text still open their section here.
                while pending and pending[0] != match:
                    level, title = pending.pop(0)
                    blocks.append(Block("heading", title, level=level, page=number))
                pending.pop(0)
                blocks.append(Block("heading", match[1], level=match[0], page=number))
                continue
            item = _BULLET.match(line)
            if item:
                paragraph.flush()
                paragraph.add(item.group(1), bullet=True)
                continue
            paragraph.add(line)
            if line[-1:] in ".:;!?" and len(line) < 0.8 * widest:
                paragraph.flush()
        paragraph.flush()
        # Outline entries whose line is not on the page are dropped: placing them
        # anywhere would put the page's text under the wrong heading.
    title = _squash(str((reader.metadata or {}).get("/Title") or ""))
    if not title:
        title = next((block.text for block in blocks if block.kind == "heading"), "")
    return title, tuple(blocks)


# -------------------------------------------------------------------- Word


def parse_docx(content: bytes) -> tuple[str, tuple[Block, ...]]:
    """Title and blocks of a Word document, paragraphs and tables in order."""
    import io

    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(io.BytesIO(content))
    blocks: list[Block] = []
    for element in document.element.body.iterchildren():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "tbl":
            table = Table(element, document)
            rows = tuple(tuple(_squash(cell.text) for cell in row.cells) for row in table.rows)
            rows = tuple(row for row in rows if any(row))
            if rows:
                blocks.append(Block("table", rows=rows))
            continue
        if tag != "p":
            continue
        paragraph = Paragraph(element, document)
        text = _squash(paragraph.text)
        if not text:
            continue
        style = (paragraph.style.name if paragraph.style is not None else "") or ""
        if style == "Title":
            blocks.append(Block("heading", text, level=1))
        elif style.startswith("Heading"):
            last = style.split()[-1]
            level = int(last) if last.isdigit() else 1
            blocks.append(Block("heading", text, level=min(level + 1, 6)))
        elif "List" in style:
            blocks.append(Block("list_item", text))
        else:
            blocks.append(Block("paragraph", text))
    title = _squash(document.core_properties.title or "")
    if not title:
        title = next((block.text for block in blocks if block.kind == "heading"), "")
    return title, tuple(blocks)


# ------------------------------------------------------------------- Excel

_PROVIDER_COLUMNS = ("provider", "cloud", "cloud provider", "platform")
_PROVIDER_VALUES = {
    "aws": "AWS",
    "azure": "AZURE",
    "on-prem": "ONPREM",
    "onprem": "ONPREM",
    "on-premises": "ONPREM",
    "private cloud": "ONPREM",
    "all": "ALL",
}


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, date):
        return value.isoformat()[:10]
    return _squash(str(value))


def parse_xlsx(content: bytes) -> tuple[str, tuple[Block, ...]]:
    """Title and blocks of a workbook: one section per sheet, one record per data row.

    A sheet whose first row has two or more filled cells is a data sheet: that
    row is the header and every later row is a record. Other sheets (a cover or
    notes sheet) are read as paragraphs, one per row.
    """
    import io

    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    title = _squash(workbook.properties.title or "") if workbook.properties else ""
    blocks: list[Block] = []
    for sheet in workbook.worksheets:
        rows = [tuple(_cell(value) for value in row) for row in sheet.iter_rows(values_only=True)]
        rows = [row for row in rows if any(row)]
        if not rows:
            continue
        blocks.append(Block("heading", _squash(sheet.title), level=2))
        header = rows[0]
        if sum(1 for value in header if value) < 2:
            for row in rows:
                blocks.append(Block("paragraph", " ".join(value for value in row if value)))
            continue
        width = max(index for index, value in enumerate(header) if value) + 1
        header = header[:width]
        provider_at = next(
            (index for index, name in enumerate(header) if name.lower() in _PROVIDER_COLUMNS),
            None,
        )
        for row in rows[1:]:
            cells = tuple(row[:width]) + ("",) * max(0, width - len(row))
            provider = None
            if provider_at is not None:
                provider = _PROVIDER_VALUES.get(cells[provider_at].strip().lower())
            blocks.append(Block("record", rows=(header, cells), cloud_provider=provider))
    workbook.close()
    return title, tuple(blocks)


PARSERS = {
    ".html": parse_html,
    ".htm": parse_html,
    ".pdf": parse_pdf,
    ".docx": parse_docx,
    ".xlsx": parse_xlsx,
}
FORMAT_NAMES = {
    ".html": "html",
    ".htm": "html",
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".md": "markdown",
}


def parse_file(path: Path) -> tuple[str, tuple[Block, ...]]:
    """Title and blocks of any supported file, chosen by its extension."""
    if path.suffix.lower() == ".md":
        raw = path.read_text(encoding="utf-8")
        header = _FRONT_MATTER.match(raw)
        return "", parse_markdown(raw[header.end() :] if header else raw)
    parser = PARSERS.get(path.suffix.lower())
    if parser is None:
        raise DocumentError(f"{path.name}: {path.suffix or 'unknown'} files are not supported")
    return parser(path.read_bytes())


# ---------------------------------------------------------- managed corpus


def load_managed_documents(
    root: Path, manifest_name: str
) -> tuple[list[SourceDocument], list[str]]:
    """Documents listed in a document-register manifest under ``root``.

    The manifest stands in for the export of a document management system: one
    entry per file, with the metadata the register holds (id, version, type,
    effective dates, owner, scope). The file itself supplies only the text.
    """
    manifest_path = root / manifest_name
    if not manifest_path.exists():
        return [], [f"No {manifest_name} under {root}"]
    documents: list[SourceDocument] = []
    skipped: list[str] = []
    for entry in json.loads(manifest_path.read_text(encoding="utf-8")):
        relative = str(entry.get("path") or "")
        path = root / relative
        if not path.exists():
            skipped.append(f"{relative}: missing")
            continue
        try:
            title, blocks = parse_file(path)
            metadata = {key: value for key, value in entry.items() if key in _REGISTER_FIELDS}
            if not metadata.get("title"):
                metadata["title"] = title
            metadata["source_format"] = FORMAT_NAMES[path.suffix.lower()]
            documents.append(
                make_document(blocks=blocks, source_uri=relative.replace("\\", "/"), **metadata)
            )
        except DocumentError as exc:
            skipped.append(str(exc))
    return documents, skipped


_REGISTER_FIELDS = (
    "document_id",
    "version",
    "title",
    "doc_type",
    "effective_from",
    "effective_to",
    "business_units",
    "cloud_provider",
    "access_roles",
    "owner",
)


def load_public_documents(root: Path) -> tuple[list[SourceDocument], list[str]]:
    """HTML pages and PDF guides listed in a download manifest under ``root``.

    Returns the documents and a note for each listed file that was skipped.
    The download date is used as the version, because these pages carry no
    version number; their effective dates are left open.
    """
    manifest_path = root / "public_download_manifest.json"
    if not manifest_path.exists():
        return [], [f"No public_download_manifest.json under {root}"]
    documents: list[SourceDocument] = []
    skipped: list[str] = []
    for entry in json.loads(manifest_path.read_text(encoding="utf-8")):
        relative = str(entry.get("path") or "")
        path = root / relative
        if entry.get("status") != "downloaded" or not path.exists():
            skipped.append(f"{relative or entry.get('name')}: not downloaded")
            continue
        suffix = path.suffix.lower()
        if suffix not in (".html", ".pdf"):
            skipped.append(f"{relative}: {path.suffix or 'unknown'} files are not parsed")
            continue
        doc_type, provider = _PUBLIC_DOC_TYPES.get(
            str(entry.get("category")), ("vendor_reference", "ALL")
        )
        try:
            title, blocks = parse_file(path)
            documents.append(
                make_document(
                    blocks=blocks,
                    source_uri=str(entry.get("source_url") or relative),
                    document_id=f"PUB-{entry['category']}-{entry['name']}".upper(),
                    version=str(entry.get("retrieved_at") or "")[:10] or "undated",
                    title=str(entry.get("title") or title or entry["name"]),
                    doc_type=doc_type,
                    cloud_provider=provider,
                    owner="public source",
                    source_format=FORMAT_NAMES[suffix],
                )
            )
        except DocumentError as exc:
            skipped.append(str(exc))
        except Exception as exc:  # a damaged download must not stop the others
            skipped.append(f"{relative}: could not be parsed ({type(exc).__name__})")
    return documents, skipped
