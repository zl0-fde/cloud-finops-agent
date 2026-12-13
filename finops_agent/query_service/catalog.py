"""Loads and validates the semantic catalog."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*$")
DEFAULT_CATALOG_PATH = Path(__file__).with_name("catalog.yaml")


def _identifier(value: str) -> str:
    if not _IDENTIFIER.match(value):
        raise ValueError(f"not a safe SQL identifier: {value!r}")
    return value


class Metric(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    column: str
    aggregation: Literal["sum"]
    kind: Literal["money", "quantity"]
    owner: str
    description: str
    requires_group_by: tuple[str, ...] = ()


class Dimension(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    column: str
    description: str = ""
    values: tuple[str, ...] = ()


class Dataset(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    relation: str
    description: str = ""
    dimensions: tuple[str, ...]
    max_months: int | None = None
    requires_filter_on_any: tuple[str, ...] = ()


class Limits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_group_by: int = Field(ge=0, le=6)
    max_rows: int = Field(ge=1, le=10_000)
    default_top_n: int = Field(ge=1)
    max_months: int = Field(ge=1)
    timeout_seconds: int = Field(ge=1, le=300)


class ScopeColumns(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    department_column: str
    project_column: str


class Catalog(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    limits: Limits
    metrics: dict[str, Metric]
    dimensions: dict[str, Dimension]
    datasets: tuple[Dataset, ...]
    scope: ScopeColumns
    currency_column: str
    period_column: str

    @model_validator(mode="after")
    def _consistent(self) -> Catalog:
        # Every name that can reach SQL text is checked once, here.
        for name, metric in self.metrics.items():
            _identifier(name)
            _identifier(metric.column)
            for required in metric.requires_group_by:
                if required not in self.dimensions:
                    raise ValueError(f"metric {name} requires unknown dimension {required}")
        for name, dimension in self.dimensions.items():
            _identifier(name)
            _identifier(dimension.column)
        for dataset in self.datasets:
            _identifier(dataset.relation)
            for dimension in (*dataset.dimensions, *dataset.requires_filter_on_any):
                if dimension not in self.dimensions:
                    raise ValueError(f"dataset {dataset.name} uses unknown dimension {dimension}")
        for column in (
            self.scope.department_column,
            self.scope.project_column,
            self.currency_column,
            self.period_column,
        ):
            _identifier(column)
        return self

    @property
    def relations(self) -> frozenset[str]:
        return frozenset(dataset.relation for dataset in self.datasets)

    def dataset_for(self, dimensions: set[str]) -> Dataset | None:
        """The first (cheapest) dataset that has every requested dimension."""
        for dataset in self.datasets:
            if dimensions <= set(dataset.dimensions):
                return dataset
        return None


def load_catalog(path: Path | str = DEFAULT_CATALOG_PATH) -> Catalog:
    with Path(path).open(encoding="utf-8") as handle:
        return Catalog.model_validate(yaml.safe_load(handle))


@lru_cache(maxsize=1)
def default_catalog() -> Catalog:
    return load_catalog()
