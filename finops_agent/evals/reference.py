"""Expected figures from hand-written SQL, independent of the query service.

The query service reads the daily pre-aggregate through its SQL builder. These
queries read the row-level fact view and the publication table directly.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb

DIVERGENCE = Decimal("0.10")


class Reference:
    def __init__(self, gold_path: Path | str) -> None:
        self._con = duckdb.connect(str(gold_path), read_only=True)

    def close(self) -> None:
        self._con.close()

    def totals(self, project_id: str, period: str) -> dict[str, dict[str, Decimal]]:
        """Invoice and amortized totals per currency for one project and month."""
        rows = self._con.execute(
            "SELECT currency, SUM(billed_cost), SUM(effective_cost) "
            "FROM gold.vw_finops_cost WHERE project_id = ? AND billing_period = ? "
            "GROUP BY currency ORDER BY currency",
            [project_id, period],
        ).fetchall()
        return {
            currency: {"billed_cost": Decimal(billed), "effective_cost": Decimal(effective)}
            for currency, billed, effective in rows
        }

    def is_closed(self, project_id: str, period: str, as_of: date) -> bool:
        """True if every source with cost for the project that month is published."""
        providers = {
            row[0]
            for row in self._con.execute(
                "SELECT DISTINCT provider FROM gold.vw_finops_cost "
                "WHERE project_id = ? AND billing_period = ?",
                [project_id, period],
            ).fetchall()
        }
        published = {
            row[0]
            for row in self._con.execute(
                "SELECT provider FROM gold.gold_publications "
                "WHERE billing_period = ? AND published_date <= ?",
                [period, as_of],
            ).fetchall()
        }
        return bool(providers) and providers <= published

    def department_of(self, project_id: str) -> str:
        return self._con.execute(
            "SELECT owning_department_code FROM gold.dim_project WHERE project_id = ?",
            [project_id],
        ).fetchone()[0]


def money(currency: str, amount: Decimal) -> str:
    return f"{currency} {amount:,.2f}"


def expected_amounts(
    totals: dict[str, dict[str, Decimal]], basis: str
) -> tuple[list[str], list[str]]:
    """Amounts an answer must quote: the asked basis, plus the other one when they diverge."""
    required: list[str] = []
    every: list[str] = []
    for currency, values in totals.items():
        required.append(money(currency, values[basis]))
        billed, effective = values["billed_cost"], values["effective_cost"]
        larger = max(abs(billed), abs(effective))
        if larger and abs(billed - effective) / larger > DIVERGENCE:
            other = "effective_cost" if basis == "billed_cost" else "billed_cost"
            required.append(money(currency, values[other]))
        every += [money(currency, billed), money(currency, effective)]
    return required, every
