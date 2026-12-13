"""What the retrieval service accepts and returns.

A search returns passages with the document, version and section they came
from, so an answer can say which version of a policy it relies on.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

DocType = Literal[
    "internal_policy",
    "sop",
    "commercial_terms",
    "data_dictionary",
    "vendor_reference",
    "finops_framework",
    "healthcare_governance",
    "resource_catalog",
]
DOC_TYPES: tuple[str, ...] = DocType.__args__  # type: ignore[attr-defined]
CloudProvider = Literal["AWS", "AZURE", "ONPREM"]
RetrievalStatus = Literal["ok", "no_data", "denied", "invalid_request", "error"]


class SearchRequest(BaseModel):
    """One search. It carries no user, role or business unit: those come from the token."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query: str = Field(min_length=3, max_length=500)
    doc_types: tuple[DocType, ...] = ()
    cloud_provider: CloudProvider | None = None
    as_of_date: date | None = Field(
        default=None, description="Find the versions in force on this date instead of today"
    )
    top_k: int = Field(default=5, ge=1, le=10)

    @field_validator("query")
    @classmethod
    def _has_words(cls, value: str) -> str:
        if not any(character.isalnum() for character in value):
            raise ValueError("query has no words")
        return " ".join(value.split())


class Passage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    passage_id: str
    document_id: str
    version: str
    title: str
    doc_type: str
    section_path: tuple[str, ...]
    page: int | None = None
    source_format: str = ""  # markdown, html, pdf, docx or xlsx
    effective_from: date | None
    effective_to: date | None
    cloud_provider: str
    business_units: tuple[str, ...]
    source_uri: str
    citation: str  # the marker an answer must use, e.g. "POL-FIN-003 v2.0"
    text: str
    bm25_rank: int | None = None
    vector_rank: int | None = None
    fused_rank: int
    rerank_score: float | None = None
    # Set when this clause was added because a retrieved passage cites it.
    cited_by: str | None = None


class RetrievalProvenance(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    index_version: str = ""
    as_of_date: str = ""
    filters_applied: str = ""
    embedding_model: str = ""
    rerank_model: str = ""
    searchable_passages: int = 0
    bm25_candidates: int = 0
    vector_candidates: int = 0
    fused_candidates: int = 0
    document_ids: tuple[str, ...] = ()
    elapsed_ms: int = 0
    revocation_version: str = ""  # the revocation list the search was filtered with


class RetrievalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: RetrievalStatus
    passages: list[Passage] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    provenance: RetrievalProvenance = Field(default_factory=RetrievalProvenance)
    error_code: str | None = None
    message: str | None = None
