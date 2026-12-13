"""Shared contracts for the rebuilt FinOps agent.

Every service boundary (query service, retrieval service, agents, API) exchanges
these Pydantic models, so a field is defined once and validated everywhere.
"""

from finops_agent.contracts.money import Money, to_decimal
from finops_agent.contracts.principal import DataScope, Principal, Role
from finops_agent.contracts.query import (
    BasisComparison,
    ChangeDecomposition,
    CompareSpec,
    CostBasis,
    Fact,
    Provenance,
    QueryResult,
    QuerySpec,
    ToolStatus,
)

__all__ = [
    "BasisComparison",
    "ChangeDecomposition",
    "CompareSpec",
    "CostBasis",
    "DataScope",
    "Fact",
    "Money",
    "Principal",
    "Provenance",
    "QueryResult",
    "QuerySpec",
    "Role",
    "ToolStatus",
    "to_decimal",
]
