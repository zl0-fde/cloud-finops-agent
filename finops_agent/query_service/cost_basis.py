"""Decides which cost basis a question means when the user did not say.

The basis is a business convention, not something for the model to infer. The
model only reports whether the user named a basis; this code fills the default
from the wording and the user's role, and records where the choice came from so
the answer can state it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from finops_agent.contracts.principal import Role
from finops_agent.contracts.query import CostBasis

BasisSource = Literal["explicit", "wording", "user_default", "role_default"]

# "How much was the bill / what did we pay" asks about the invoice.
_BILLED_WORDING = re.compile(
    r"\b(bill|bills|billed|invoice|invoiced|invoices|paid|pay|payment|payable)\b", re.IGNORECASE
)
# "How much did we spend / what did it cost" asks about consumption.
_EFFECTIVE_WORDING = re.compile(
    r"\b(spend|spent|spending|cost|costs|consumed|consumption|trend|run rate)\b", re.IGNORECASE
)

_ROLE_DEFAULT: dict[Role, CostBasis] = {
    "finance_analyst": "billed_cost",
    "cloud_engineer": "effective_cost",
    "manager": "effective_cost",
    "admin": "effective_cost",
}

BASIS_LABEL: dict[CostBasis, str] = {
    "billed_cost": "invoice basis (billed cost)",
    "effective_cost": "amortized basis (effective cost)",
    "list_cost": "list price (on-demand rate)",
}


@dataclass(frozen=True)
class BasisDecision:
    cost_basis: CostBasis
    source: BasisSource

    @property
    def label(self) -> str:
        return BASIS_LABEL[self.cost_basis]


def resolve_cost_basis(
    *,
    explicit: CostBasis | None,
    question: str,
    role: Role,
    user_default: CostBasis | None = None,
) -> BasisDecision:
    """Pick the cost basis in a fixed order of precedence.

    1. The basis the user named.
    2. Invoice wording ("bill", "paid"), checked before consumption wording
       ("spend", "cost") because "how much was the bill" contains neither cost
       word while "what did the bill cost" is still about the invoice.
    3. The user's saved default.
    4. The default for the user's role (finance sees invoice basis).
    """
    if explicit is not None:
        return BasisDecision(explicit, "explicit")
    if _BILLED_WORDING.search(question):
        return BasisDecision("billed_cost", "wording")
    if _EFFECTIVE_WORDING.search(question):
        return BasisDecision("effective_cost", "wording")
    if user_default is not None:
        return BasisDecision(user_default, "user_default")
    return BasisDecision(_ROLE_DEFAULT[role], "role_default")
