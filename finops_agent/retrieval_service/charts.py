"""Charts in PDF documents: read by a vision model, checked by code, then indexed.

A policy or data dictionary sometimes carries its key figures only in a chart.
The text index cannot see them, so each chart is turned into a short
description and indexed as its own passage. A model reads the chart; whether
what it read may enter the index is decided here, in code:

1. Every image on every page of the PDF is extracted (``extract_charts``).
2. The reader (``ClaudeChartReader``: Claude Sonnet with vision) returns a fixed
   JSON shape: title, category, unit, the values it read, one sentence of takeaway.
3. ``verify`` checks the shape, then looks for every value in the text of the
   same page. A chart passes only if every value is found there.
4. A chart that fails, or whose page states none of its numbers, goes to the
   review queue and stays out of the index until a person approves it.
5. Charts of cost figures (a currency unit) are never indexed: amounts come
   from the cost data, not from documents.

An indexed chart is one passage under a "Charts" heading, on its page, with a
link to the page (``<source_uri>#page=N``).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from finops_agent.retrieval_service.documents import Block, SourceDocument

CHART_PROMPT_VERSION = "charts-2026.12.1"
CURRENCIES = {"SGD", "USD", "EUR", "GBP", "AUD", "MYR", "JPY", "CNY", "RMB", "HKD", "$"}
Status = Literal["verified", "needs_review", "approved", "rejected"]

CHART_PROMPT = """\
You read one chart from a policy or reference document and describe it exactly.
Return one JSON object and nothing else:
{"title": string, "category": string, "unit": string,
 "values": [{"label": string, "value": number}], "takeaway": string}

Rules:
- title: the chart's own title, as printed. category: what the bars, slices or points are.
- unit: as printed on the axis or legend, e.g. "%", "days", "count". "" if none is shown.
- values: one entry per bar, slice or labelled point, with the number as printed on the
  chart. If a number is not printed, read it from the axis and round to what the axis allows.
- takeaway: one sentence on what the chart shows. Use only numbers that are in values.
- Do not add anything that is not on the chart.
"""


class ChartValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    value: float


class ChartDescription(BaseModel):
    """What the reader returns for one chart. Nothing here is trusted before ``verify``."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=160)
    category: str = Field(min_length=1, max_length=80)
    unit: str = Field(default="", max_length=20)
    values: list[ChartValue] = Field(min_length=1, max_length=40)
    takeaway: str = Field(min_length=3, max_length=300)


@dataclass(frozen=True)
class ChartImage:
    document_id: str
    version: str
    page: int  # 1-based
    name: str
    data: bytes
    page_text: str

    @property
    def chart_id(self) -> str:
        digest = hashlib.sha256(self.data).hexdigest()[:12]
        return f"{self.document_id}@{self.version}#p{self.page}-{digest}"


@dataclass
class ChartResult:
    chart: ChartImage
    status: Status
    description: ChartDescription | None
    reasons: list[str] = field(default_factory=list)
    reader: str = ""

    @property
    def indexable(self) -> bool:
        return self.status in ("verified", "approved") and self.description is not None


class ChartReader(Protocol):
    model_id: str

    def read(self, image: bytes, media_type: str) -> str:
        """The reader's raw reply: one JSON object as text."""


# --------------------------------------------------------------------- extract


def extract_charts(content: bytes, document_id: str, version: str) -> list[ChartImage]:
    """Every embedded image of a PDF, with the text of the page it is on."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    charts: list[ChartImage] = []
    for number, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        for image in page.images:
            charts.append(ChartImage(document_id, version, number, image.name, image.data, text))
    return charts


def _media_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    # pypdf hands back other encodings as they were stored; re-encode to PNG.
    return "image/png"


def _as_png(data: bytes) -> bytes:
    if data.startswith(b"\x89PNG") or data[:3] == b"\xff\xd8\xff":
        return data
    from PIL import Image

    buffer = io.BytesIO()
    Image.open(io.BytesIO(data)).save(buffer, format="PNG")
    return buffer.getvalue()


# ---------------------------------------------------------------------- verify

_NUMBER = re.compile(r"(?<![\w.])-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])-?\d+(?:\.\d+)?")


def numbers_in(text: str) -> set[Decimal]:
    found: set[Decimal] = set()
    for match in _NUMBER.findall(text):
        try:
            found.add(Decimal(match.replace(",", "")).normalize())
        except InvalidOperation:
            continue
    return found


def _matches(value: float, numbers: set[Decimal]) -> bool:
    wanted = Decimal(str(value))
    # A value read as 41.0 matches "41"; one read as 12.5 matches "12.5" or "12.50".
    return any(abs(number - wanted) < Decimal("0.005") for number in numbers)


def verify(chart: ChartImage, reply: str) -> tuple[ChartDescription | None, list[str]]:
    """Check one reply: its shape, its unit, and each value against the page text."""
    try:
        description = ChartDescription.model_validate(json.loads(reply))
    except (ValueError, ValidationError) as exc:
        return None, [f"the reply is not a valid chart description ({type(exc).__name__})"]
    reasons: list[str] = []
    if description.unit.strip().upper() in CURRENCIES:
        reasons.append("the chart shows cost figures, which are never indexed from documents")
    numbers = numbers_in(chart.page_text)
    if not numbers:
        reasons.append(f"page {chart.page} states no numbers to check the chart against")
    else:
        missing = [item for item in description.values if not _matches(item.value, numbers)]
        for item in missing:
            reasons.append(f"{item.label} = {item.value:g} is not stated on page {chart.page}")
    for number in numbers_in(description.takeaway):
        if not any(
            abs(Decimal(str(v.value)) - number) < Decimal("0.005") for v in description.values
        ):
            reasons.append(f"the takeaway states {number}, which is not one of the values")
    return description, reasons


def process_charts(charts: Iterable[ChartImage], reader: ChartReader) -> list[ChartResult]:
    results: list[ChartResult] = []
    for chart in charts:
        data = _as_png(chart.data)
        try:
            reply = reader.read(data, _media_type(data))
        except Exception as exc:  # a failed read is a chart for a person to look at
            results.append(
                ChartResult(
                    chart,
                    "needs_review",
                    None,
                    [f"reading failed: {type(exc).__name__}"],
                    reader.model_id,
                )  # fmt: skip
            )
            continue
        description, reasons = verify(chart, reply)
        status: Status = "verified" if description is not None and not reasons else "needs_review"
        results.append(ChartResult(chart, status, description, reasons, reader.model_id))
    return results


# ---------------------------------------------------------------------- index


def chart_text(description: ChartDescription) -> str:
    unit = f" {description.unit}" if description.unit else ""
    values = "; ".join(f"{item.label}: {item.value:g}{unit}" for item in description.values)
    return f"{description.title}. {description.category}. Values: {values}. {description.takeaway}"


def with_charts(document: SourceDocument, results: Iterable[ChartResult]) -> SourceDocument:
    """The document with one passage per verified or approved chart, under "Charts"."""
    accepted = [
        result
        for result in results
        if result.indexable and result.chart.document_id == document.document_id
        and result.chart.version == document.version
    ]  # fmt: skip
    if not accepted:
        return document
    blocks = [*document.blocks, Block("heading", "Charts", level=1)]
    for result in sorted(accepted, key=lambda item: (item.chart.page, item.chart.name)):
        assert result.description is not None
        link = f"{document.source_uri}#page={result.chart.page}" if document.source_uri else ""
        page = result.chart.page
        blocks.append(Block("heading", f"Chart on page {page}: {result.description.title}",
                            level=2, page=page))  # fmt: skip
        text = chart_text(result.description) + (f" Source: {link}" if link else "")
        blocks.append(Block("paragraph", text, page=page))
    # The hash is recomputed so the ingestion pipeline sees the document as changed.
    from finops_agent.retrieval_service.documents import _hash_document

    updated = replace(document, blocks=tuple(blocks))
    metadata = {
        "document_id": updated.document_id,
        "version": updated.version,
        "doc_type": updated.doc_type,
    }
    return replace(updated, content_hash=_hash_document(metadata, updated.blocks))


# --------------------------------------------------------------------- reader


class ClaudeChartReader:
    """Claude with vision. The client is injected; ``anthropic.Anthropic()`` in use."""

    def __init__(self, client: Any, model_id: str = "claude-sonnet-5-5", max_tokens: int = 2048):
        self.model_id = model_id
        self._client = client
        self._max_tokens = max_tokens

    def read(self, image: bytes, media_type: str) -> str:
        response = self._client.messages.create(
            model=self.model_id,
            max_tokens=self._max_tokens,
            system=CHART_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": base64.b64encode(image).decode("ascii"),
                            },
                        },
                        {"type": "text", "text": "Describe this chart."},
                    ],
                }
            ],
        )
        blocks = getattr(response, "content", None) or response.get("content", [])
        return "".join(
            (getattr(block, "text", None) or (block.get("text") if isinstance(block, dict) else ""))
            or ""
            for block in blocks
            if (getattr(block, "type", None) or block.get("type")) == "text"
        ).strip()


# ----------------------------------------------------------------- the queue


class ReviewQueue(Protocol):
    def queue_chart(self, **fields: Any) -> None: ...

    def chart_reviews(self, status: str | None = None) -> list[dict[str, Any]]: ...


def apply_reviews(results: list[ChartResult], queue: ReviewQueue) -> list[ChartResult]:
    """Queue what needs a person; apply decisions already taken on earlier runs.

    A chart a person approved is indexed with the description they approved; a
    rejected one is never indexed, even if a later read would pass the checks.
    """
    decided = {
        item["chart_id"]: item
        for item in queue.chart_reviews()
        if item["status"] in ("approved", "rejected")
    }
    final: list[ChartResult] = []
    for result in results:
        decision = decided.get(result.chart.chart_id)
        if decision is not None:
            description = (
                ChartDescription.model_validate(decision["description"])
                if decision["description"]
                else None
            )
            final.append(replace(result, status=decision["status"], description=description))
            continue
        if result.status == "needs_review":
            queue.queue_chart(
                chart_id=result.chart.chart_id,
                document_id=result.chart.document_id,
                version=result.chart.version,
                page=result.chart.page,
                description=result.description.model_dump() if result.description else None,
                reasons=result.reasons,
                reader=result.reader,
            )
        final.append(result)
    return final
