"""Request and response contracts of the query service.

The model never writes SQL. It fills a ``QuerySpec`` (metric, dimensions,
filters, period); the query service validates it against the semantic catalog
and builds the SQL.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CostBasis = Literal["billed_cost", "effective_cost", "list_cost"]

ToolStatus = Literal[
    "ok",
    "no_data",
    "period_not_closed",
    "needs_clarification",
    "denied",
    "invalid_request",
    "unsupported",
    "error",
]

_PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _check_period(value: str) -> str:
    if not _PERIOD.match(value):
        raise ValueError("period must be YYYY-MM")
    return value


class QuerySpec(BaseModel):
    """One aggregate question: a metric over a period, optionally grouped."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric: str = Field(description="A metric name from the semantic catalog")
    period_start: str = Field(description="First billing month, YYYY-MM, inclusive")
    period_end: str = Field(description="Last billing month, YYYY-MM, inclusive")
    group_by: tuple[str, ...] = ()
    filters: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    top_n: int | None = Field(default=None, ge=1, le=500)

    _periods = field_validator("period_start", "period_end")(_check_period)

    @model_validator(mode="after")
    def _ordered(self) -> QuerySpec:
        if self.period_end < self.period_start:
            raise ValueError("period_end must not be before period_start")
        return self


class CompareSpec(BaseModel):
    """Compare one metric between two billing months."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric: CostBasis
    period_prev: str
    period_curr: str
    filters: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    breakdown_by: str | None = Field(
        default=None, description="Optional dimension for a top-changes breakdown"
    )
    top_n: int = Field(default=10, ge=1, le=50)

    _periods = field_validator("period_prev", "period_curr")(_check_period)

    @model_validator(mode="after")
    def _distinct(self) -> CompareSpec:
        if self.period_prev == self.period_curr:
            raise ValueError("period_prev and period_curr must differ")
        return self


class Fact(BaseModel):
    """One number the answer may quote. Answers cite facts by ``fact_id``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact_id: str
    name: str
    value: Decimal
    unit: str = Field(description="Currency code, or a unit such as 'percent' or 'Hrs'")
    metric: str | None = None
    period: str | None = None
    dimensions: dict[str, str] = Field(default_factory=dict)
    query_id: str


class Provenance(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    query_ids: tuple[str, ...] = ()
    engine: str = ""
    dataset: str = ""
    catalog_version: str = ""
    as_of: str = ""
    data_through: dict[str, str] = Field(
        default_factory=dict, description="Latest closed billing month per source"
    )
    scope_applied: str = ""
    sql: tuple[str, ...] = ()


class BasisComparison(BaseModel):
    """Returned when invoice and amortized cost differ by more than the threshold."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    currency: str
    billed_cost: Decimal
    effective_cost: Decimal
    difference: Decimal
    difference_pct: Decimal
    drivers: tuple[dict[str, Any], ...] = ()


class ChangeDecomposition(BaseModel):
    """A month-over-month change split into fixed components.

    ``usage_change + rate_change + credit_adjustment_change + other_change``
    always equals ``total_change``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    currency: str
    total_prev: Decimal
    total_curr: Decimal
    total_change: Decimal
    usage_change: Decimal
    rate_change: Decimal
    credit_adjustment_change: Decimal
    other_change: Decimal
    credit_adjustment_share: Decimal = Field(
        description=(
            "abs(credit_adjustment_change) / abs(total_change). 0 when nothing moved; "
            "1 when credits moved but the net change is zero"
        )
    )
    one_off_dominant: bool = Field(
        description="True when credits and adjustments are at least 30% of the change"
    )


class QueryResult(BaseModel):
    """The envelope every query-service tool returns."""

    model_config = ConfigDict(extra="forbid")

    status: ToolStatus
    cost_basis: CostBasis | None = None
    facts: list[Fact] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    truncated: bool = False
    basis_comparison: list[BasisComparison] = Field(default_factory=list)
    decomposition: list[ChangeDecomposition] = Field(default_factory=list)
    one_off_items: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Credit and adjustment lines behind a change, with their original month",
    )
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    provenance: Provenance = Field(default_factory=Provenance)
    error_code: str | None = None
    message: str | None = None
