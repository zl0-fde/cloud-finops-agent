"""Fixed scenarios planted in the synthetic Gold data.

Random background projects make the data look realistic; these hand-built
projects make specific situations reproducible to the cent, so tests, demos and
the evaluation set can assert exact numbers.

All amounts are synthetic. Each scenario reproduces one failure story (two cost
bases, a credit read as a usage drop, an unclosed month) so it can be replayed
locally.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

# A fixed "today" for demos: the May 2026 cloud bill closed on Saturday 20 June
# and was published the next business day, Monday 22 June.
DEFAULT_AS_OF = "2026-06-22"


@dataclass(frozen=True)
class CreditScenario:
    """A one-off vendor credit that looks like a usage drop if you only read net cost."""

    project_id: str = "PRJ-0101"
    project_name: str = "Radiology Image Archive"
    department_code: str = "RGH-CLIN"
    currency: str = "SGD"
    period_prev: str = "2026-04"
    period_curr: str = "2026-05"
    usage_cost: Decimal = Decimal("86000.00")
    credit: Decimal = Decimal("-9000.00")
    credit_original_period: str = "2026-03"
    net_curr: Decimal = Decimal("77000.00")
    as_of: str = "2026-06-22"


@dataclass(frozen=True)
class CostBasisScenario:
    """An upfront Savings Plan makes invoice cost and amortized cost disagree."""

    project_id: str = "PRJ-0102"
    project_name: str = "Patient Portal Platform"
    department_code: str = "NCH-DIGI"
    currency: str = "SGD"
    period: str = "2025-07"
    upfront_purchase: Decimal = Decimal("36000.00")
    monthly_amortization: Decimal = Decimal("3000.00")
    other_cost: Decimal = Decimal("81000.00")
    billed_total: Decimal = Decimal("117000.00")
    effective_total: Decimal = Decimal("84000.00")
    as_of: str = "2025-09-15"


@dataclass(frozen=True)
class UnclosedMonthScenario:
    """Asking for last month before finance has closed it."""

    as_of: str = "2026-04-08"
    requested_period: str = "2026-03"
    latest_closed_cloud: str = "2026-02"
    latest_closed_onprem: str = "2026-03"
    cloud_close_date: str = "2026-04-20"


@dataclass(frozen=True)
class EndingProjectScenario:
    """A commitment recommendation for a project that ends before the term does."""

    project_id: str = "PRJ-0103"
    project_name: str = "Genomics Research Sandbox"
    department_code: str = "GRI-RSCH"
    project_end_date: str = "2026-09-30"
    recommendation_id: str = "REC-0103-SP"
    commitment_term_months: int = 12


@dataclass(frozen=True)
class CriticalResourceScenario:
    """A rightsizing recommendation on a critical production database."""

    project_id: str = "PRJ-0104"
    project_name: str = "Emergency Triage System"
    department_code: str = "EBH-CLIN"
    resource_id: str = "db-triage-primary"
    recommendation_id: str = "REC-0104-RS"
    estimated_monthly_savings: Decimal = Decimal("8200.00")


@dataclass(frozen=True)
class AmbiguousNameScenario:
    """Two projects share one official name in different institutions."""

    name: str = "Patient Portal Platform"
    project_ids: tuple[str, ...] = ("PRJ-0102", "PRJ-0106")
    keyword: str = "patient portal"
    keyword_project_ids: tuple[str, ...] = ("PRJ-0102", "PRJ-0105", "PRJ-0106")


@dataclass(frozen=True)
class LateAdjustmentScenario:
    """A re-rating adjustment for a closed month, billed two months later.

    February 2026 closed at the flat SGD 22,400.00; the vendor re-rated it and
    billed the difference in May. May looks SGD 4,800.00 dearer although usage
    did not move, and February must still read as it was closed.
    """

    project_id: str = "PRJ-0105"
    project_name: str = "Patient Portal Analytics"
    department_code: str = "SMC-DATA"
    resource_id: str = "i-ppa-etl"
    period_prev: str = "2026-04"
    period_curr: str = "2026-05"
    monthly_usage: Decimal = Decimal("22400.00")
    adjustment: Decimal = Decimal("4800.00")
    original_period: str = "2026-02"
    as_of: str = "2026-06-22"


CREDIT = CreditScenario()
LATE_ADJUSTMENT = LateAdjustmentScenario()
COST_BASIS = CostBasisScenario()
UNCLOSED_MONTH = UnclosedMonthScenario()
ENDING_PROJECT = EndingProjectScenario()
CRITICAL_RESOURCE = CriticalResourceScenario()
AMBIGUOUS_NAME = AmbiguousNameScenario()
