"""Deterministic synthetic Gold layer, loaded into a local DuckDB file.

This replaces the S3 Gold tables that Athena reads in production. The shape
follows the lakehouse design: seven dimensions, one cost fact at allocation
grain, a daily pre-aggregate, budget and vendor-recommendation reference tables
and a publication table that records which billing months finance has closed.

Currency: ``fact_finops_cost`` keeps each bill's own currency (SGD or USD), so it
reconciles to the invoices. ``ref_fx_rate`` holds one month-end rate per currency
and month. The serving view, the daily aggregate and the budget, recommendation
and coverage tables that the agent reads are in SGD, with the source currency,
source amount and rate kept beside each converted amount.

Everything is derived from one seed, so two runs produce identical data.
"""

from __future__ import annotations

import calendar
import csv
import hashlib
import random
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

import duckdb

from finops_agent.query_service.periods import (
    ALL_PROVIDERS,
    add_business_days,
    close_date,
    month_bounds,
    parse_period,
    period_range,
    shift_period,
)
from finops_agent.synthetic import scenarios

SCHEMA = "gold"
UNKNOWN_KEY = -1
GOLD_MODEL_VERSION = "gold-focus-v3-late-adjustment"  # bump whenever the planted data changes
# Months loaded from real billing exports carry this prefix in gold_publications.
# A file holding any of them is never deleted or rebuilt as synthetic data.
INGESTED_MODEL_PREFIX = "focus-ingest-"

# Reporting currency. The fact table keeps each bill's own currency, so it still
# reconciles to the invoices; everything the agent reads is converted to SGD with
# the month's rate, and keeps the source currency, source amount and rate.
REPORTING_CURRENCY = "SGD"
FX_RATE_SOURCE = "synthetic month-end rate (not a real quote)"


def fx_rate_to_sgd(currency: str, period: str) -> Decimal:
    """Month-end rate from ``currency`` to SGD for a billing period. Synthetic, deterministic."""
    if currency == REPORTING_CURRENCY:
        return Decimal("1")
    if currency == "USD":
        year, month = parse_period(period)
        return Decimal("1.3200") + Decimal("0.0040") * ((year * 12 + month) * 5 % 11)
    raise ValueError(f"No synthetic rate for {currency}")


def to_sgd(amount: Decimal, currency: str, period: str) -> Decimal:
    return (amount * fx_rate_to_sgd(currency, period)).quantize(Decimal("0.01"), ROUND_HALF_EVEN)


@dataclass(frozen=True)
class GoldConfig:
    seed: int = 20260622
    n_projects: int = 300
    start_period: str = "2025-04"
    end_period: str = "2026-05"

    @classmethod
    def small(cls) -> GoldConfig:
        """A fast dataset for tests: same scenarios, fewer background projects."""
        return cls(n_projects=40)


@dataclass
class GoldSummary:
    path: Path
    row_counts: dict[str, int] = field(default_factory=dict)


# --------------------------------------------------------------------------- org

CLUSTERS = {
    "CEN": "Central Health Cluster",
    "EST": "Eastern Health Cluster",
    "WST": "Western Health Cluster",
}

INSTITUTIONS = [
    ("RGH", "Riverside General Hospital", "CEN", ("CLIN", "DIGI")),
    ("NCH", "Northpoint Community Hospital", "CEN", ("DIGI", "DATA")),
    ("EBH", "Eastbay Hospital", "EST", ("CLIN", "INFR")),
    ("SMC", "Sunrise Medical Centre", "EST", ("DATA", "CORP")),
    ("WVH", "Westvale Hospital", "WST", ("DIGI", "CLIN")),
    ("HPC", "Harbour Polyclinics", "WST", ("CORP", "DIGI")),
    ("GSS", "Group Shared Services", "CEN", ("INFR", "FINO")),
    ("GRI", "Group Research Institute", "EST", ("RSCH", "DATA")),
]

DEPARTMENT_TYPES = {
    "CLIN": "Clinical Systems",
    "DIGI": "Digital Services",
    "DATA": "Data and Analytics",
    "INFR": "Infrastructure",
    "CORP": "Corporate Systems",
    "RSCH": "Research Computing",
    "FINO": "Central FinOps",
}

# provider -> (service, usage unit, list price in 1e-4 currency units, region)
SERVICES = {
    "AWS": [
        ("Amazon EC2", "Hrs", 1920, "ap-southeast-1"),
        ("Amazon RDS", "Hrs", 4800, "ap-southeast-1"),
        ("Amazon S3", "GB-Mo", 250, "ap-southeast-1"),
        ("Amazon EKS", "Hrs", 1000, "ap-southeast-1"),
    ],
    "AZURE": [
        ("Virtual Machines", "Hrs", 2100, "southeastasia"),
        ("Azure SQL Database", "Hrs", 5500, "southeastasia"),
        ("Storage Accounts", "GB-Mo", 300, "southeastasia"),
        ("Azure Kubernetes Service", "Hrs", 1200, "southeastasia"),
    ],
    "ONPREM": [
        ("Private Cloud VM", "Hrs", 900, "sg-dc1"),
        ("Private Cloud Database", "Hrs", 3000, "sg-dc1"),
        ("Private Cloud Storage", "GB-Mo", 150, "sg-dc1"),
    ],
}

PROJECT_DOMAINS = [
    "Cardiology", "Oncology", "Pharmacy", "Laboratory", "Radiology", "Outpatient",
    "Inpatient", "Finance", "Workforce", "Supply Chain", "Telehealth", "Pathology",
    "Nursing", "Rehabilitation", "Dental", "Paediatrics", "Geriatrics", "Surgery",
    "Intensive Care", "Mental Health",
]  # fmt: skip

PROJECT_SYSTEMS = [
    "Data Lake", "Scheduling Service", "Reporting Hub", "Integration Gateway",
    "Records Viewer", "Analytics Workbench", "Mobile Backend", "Imaging Pipeline",
    "Billing Interface", "Knowledge Base", "Workflow Engine", "Device Telemetry",
    "Appointment API", "Document Store", "Inventory Tracker",
]  # fmt: skip


def stable_key(*parts: str) -> int:
    """A surrogate key from the business key: reruns never renumber rows."""
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def _fmt_cents(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _cents(amount: object) -> int:
    return int(round(float(str(amount)) * 100))


def _split_evenly(total: int, parts: int) -> list[int]:
    """Split an integer into ``parts`` integers that sum back exactly."""
    sign = -1 if total < 0 else 1
    base, remainder = divmod(abs(total), parts)
    return [sign * (base + (1 if index < remainder else 0)) for index in range(parts)]


def _days(period: str) -> list[date]:
    year, month = parse_period(period)
    return [date(year, month, day) for day in range(1, calendar.monthrange(year, month)[1] + 1)]


@dataclass(frozen=True)
class _Account:
    provider: str
    account_id: str
    account_name: str
    currency: str


@dataclass(frozen=True)
class _Project:
    project_id: str
    name: str
    aliases: tuple[str, ...]
    institution: str
    department_code: str
    start_date: str
    end_date: str | None


@dataclass(frozen=True)
class _Resource:
    provider: str
    account: _Account
    resource_id: str
    name: str
    service: str
    unit: str
    region: str
    environment: str
    criticality: str
    project_id: str | None


class _Builder:
    def __init__(self, config: GoldConfig) -> None:
        self.config = config
        self.periods = period_range(config.start_period, config.end_period)
        self.rng = random.Random(config.seed)
        self.departments: dict[str, dict] = {}
        self.accounts: list[_Account] = []
        self.projects: list[_Project] = []
        self.resources: list[_Resource] = []
        self.recommendations: list[tuple] = []
        self.commitments: list[tuple] = []
        self.monthly_effective: dict[tuple[str, str, str], int] = defaultdict(int)
        self._fact_writer: csv.writer | None = None
        self.fact_rows = 0

    # ---------------------------------------------------------------- dimensions

    def build_org(self) -> None:
        index = 0
        for code, name, cluster, department_types in INSTITUTIONS:
            for department_type in department_types:
                department_code = f"{code}-{department_type}"
                self.departments[department_code] = {
                    "cost_center": f"CC{1000 + index}",
                    "department_name": f"{name} {DEPARTMENT_TYPES[department_type]}",
                    "institution_code": code,
                    "institution_name": name,
                    "cluster_code": cluster,
                }
                index += 1

    def build_accounts(self) -> None:
        count = self.config.n_projects
        institutions = [code for code, *_ in INSTITUTIONS]
        for position in range(max(4, count // 10)):
            owner = institutions[position % len(institutions)].lower()
            account_id = f"{self.rng.randrange(10**11, 10**12):012d}"
            self.accounts.append(
                _Account("AWS", account_id, f"aws-{owner}-{position + 1:02d}", "USD")
            )
        for position in range(max(2, count // 30)):
            owner = institutions[position % len(institutions)].lower()
            raw = f"{self.rng.getrandbits(128):032x}"
            subscription = f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"
            self.accounts.append(
                _Account("AZURE", subscription, f"azure-{owner}-{position + 1:02d}", "SGD")
            )
        self.onprem = _Account("ONPREM", "onprem-private-cloud", "Private cloud", "SGD")
        self.accounts.append(self.onprem)
        # Scenario accounts are billed in SGD so the planted amounts read as written.
        self.aws_sgd = _Account("AWS", "810000000101", "aws-clinical-sgd", "SGD")
        self.aws_shared = _Account("AWS", "810000000900", "aws-gss-shared", "USD")
        self.accounts.extend([self.aws_sgd, self.aws_shared])

    def build_projects(self) -> None:
        fixed = [
            _Project(
                "PRJ-0101", "Radiology Image Archive", ("RIA", "PACS archive"),
                "RGH", "RGH-CLIN", "2023-01-01", None,
            ),
            _Project(
                "PRJ-0102", "Patient Portal Platform", ("PPP",),
                "NCH", "NCH-DIGI", "2023-06-01", None,
            ),
            _Project(
                "PRJ-0103", "Genomics Research Sandbox", ("genomics sandbox",),
                "GRI", "GRI-RSCH", "2025-01-01", scenarios.ENDING_PROJECT.project_end_date,
            ),
            _Project(
                "PRJ-0104", "Emergency Triage System", ("ED triage", "ETS"),
                "EBH", "EBH-CLIN", "2022-09-01", None,
            ),
            _Project(
                "PRJ-0105", "Patient Portal Analytics", ("portal analytics",),
                "SMC", "SMC-DATA", "2024-03-01", None,
            ),
            _Project(
                "PRJ-0106", "Patient Portal Platform", ("WVH portal",),
                "WVH", "WVH-DIGI", "2024-08-01", None,
            ),
            _Project(
                "PRJ-SHARED-NET", "Shared Network Platform", ("shared network",),
                "GSS", "GSS-INFR", "2021-01-01", None,
            ),
        ]  # fmt: skip
        self.projects.extend(fixed)
        names = [f"{domain} {system}" for domain in PROJECT_DOMAINS for system in PROJECT_SYSTEMS]
        self.rng.shuffle(names)
        departments = [code for code in self.departments if not code.endswith("-FINO")]
        background = max(0, self.config.n_projects - len(fixed))
        for position in range(background):
            name = names[position % len(names)]
            if position >= len(names):
                name = f"{name} {position // len(names) + 1}"
            department_code = self.rng.choice(departments)
            alias = "-".join(word[:4].lower() for word in name.split()[:2])
            ends = self.rng.random() < 0.08
            self.projects.append(
                _Project(
                    f"PRJ-{1001 + position}",
                    name,
                    (alias,),
                    department_code.split("-")[0],
                    department_code,
                    f"{self.rng.randint(2021, 2024)}-{self.rng.randint(1, 12):02d}-01",
                    f"2026-{self.rng.randint(7, 12):02d}-28" if ends else None,
                )
            )

    # --------------------------------------------------------------------- facts

    def _emit(
        self,
        resource: _Resource,
        day: date,
        period: str,
        *,
        category: str,
        quantity_h: int,
        billed: int,
        effective: int,
        list_cost: int,
        department_code: str | None,
        allocation_id: str = "direct",
        allocation_pct: str = "100.00",
        original_period: str = "",
        tag_status: str = "tagged",
        record_suffix: str = "",
    ) -> None:
        source_record_id = (
            f"{resource.provider}:{period}:{resource.resource_id}:"
            f"{day:%d}:{category}{record_suffix}"
        )
        project_key = (
            stable_key("project", resource.project_id) if resource.project_id else UNKNOWN_KEY
        )
        application_key = (
            stable_key("application", resource.project_id) if resource.project_id else UNKNOWN_KEY
        )
        cost_center_key = (
            stable_key("cost_center", department_code) if department_code else UNKNOWN_KEY
        )
        assert self._fact_writer is not None
        self._fact_writer.writerow(
            (
                stable_key("fact", source_record_id, allocation_id),
                day.isoformat(),
                period,
                int(f"{day:%Y%m%d}"),
                resource.provider,
                stable_key("account", resource.provider, resource.account.account_id),
                stable_key("resource", resource.provider, resource.resource_id),
                project_key,
                application_key,
                cost_center_key,
                resource.service,
                category,
                original_period,
                resource.account.currency,
                _fmt_cents(quantity_h),
                resource.unit,
                _fmt_cents(billed),
                _fmt_cents(effective),
                _fmt_cents(list_cost),
                source_record_id,
                allocation_id,
                allocation_pct,
                tag_status,
                f"{resource.provider.lower()}_billing",
                f"batch-{period}",
                1,
            )
        )
        self.fact_rows += 1
        if resource.project_id:
            self.monthly_effective[(resource.project_id, period, resource.account.currency)] += (
                effective
            )

    def _emit_month(
        self,
        resource: _Resource,
        period: str,
        department_code: str | None,
        *,
        billed: int,
        effective: int,
        list_cost: int,
        quantity_h: int,
    ) -> None:
        """Spread exact monthly totals evenly over the days of the month."""
        days = _days(period)
        split = [
            _split_evenly(value, len(days)) for value in (quantity_h, billed, effective, list_cost)
        ]
        for index, day in enumerate(days):
            self._emit(
                resource, day, period, category="usage", quantity_h=split[0][index],
                billed=split[1][index], effective=split[2][index], list_cost=split[3][index],
                department_code=department_code,
            )  # fmt: skip

    def _department_of(self, project_id: str) -> str:
        return next(p.department_code for p in self.projects if p.project_id == project_id)

    def _add_resource(self, resource: _Resource) -> _Resource:
        self.resources.append(resource)
        return resource

    def build_scenarios(self) -> None:
        self._credit_scenario()
        self._cost_basis_scenario()
        self._optimization_scenarios()
        self._late_adjustment_scenario()
        self._flat_project("PRJ-0106", "i-wvh-portal", "Amazon EC2", 31_750_00)
        self._shared_and_unknown()

    def _late_adjustment_scenario(self) -> None:
        scenario = scenarios.LATE_ADJUSTMENT
        resource = self._flat_project(
            scenario.project_id, scenario.resource_id, "Amazon EC2", _cents(scenario.monthly_usage)
        )
        amount = _cents(scenario.adjustment)
        self._emit(
            resource, date(2026, 5, 12), scenario.period_curr, category="adjustment", quantity_h=0,
            billed=amount, effective=amount, list_cost=0,
            department_code=scenario.department_code,
            original_period=scenario.original_period,
        )  # fmt: skip

    def _credit_scenario(self) -> None:
        scenario = scenarios.CREDIT
        fleet = self._add_resource(
            _Resource("AWS", self.aws_sgd, "i-ria-fleet", "RIA archive compute fleet",
                      "Amazon EC2", "Hrs", "ap-southeast-1", "prod", "critical",
                      scenario.project_id)
        )  # fmt: skip
        top = _cents(scenario.usage_cost)
        for index, period in enumerate(self.periods):
            # Ramp up to the planted level and stay flat from February 2026.
            months_before_flat = max(0, self.periods.index("2026-02") - index)
            total = top - 800_00 * months_before_flat
            # 0.50 per hour: equal cost means equal usage, so April and May 2026
            # have identical quantities and the whole change is the credit.
            self._emit_month(
                fleet, period, scenario.department_code,
                billed=total, effective=total, list_cost=total, quantity_h=total * 2,
            )  # fmt: skip
        credit = _cents(scenario.credit)
        self._emit(
            fleet, date(2026, 5, 18), scenario.period_curr, category="credit", quantity_h=0,
            billed=credit, effective=credit, list_cost=0,
            department_code=scenario.department_code,
            original_period=scenario.credit_original_period,
        )  # fmt: skip

    def _cost_basis_scenario(self) -> None:
        scenario = scenarios.COST_BASIS
        department = scenario.department_code
        web = self._add_resource(
            _Resource("AWS", self.aws_sgd, "i-ppp-web", "Patient portal web tier",
                      "Amazon EC2", "Hrs", "ap-southeast-1", "prod", "high", scenario.project_id)
        )  # fmt: skip
        core = self._add_resource(
            _Resource("AWS", self.aws_sgd, "i-ppp-core", "Patient portal core services",
                      "Amazon EC2", "Hrs", "ap-southeast-1", "prod", "high", scenario.project_id)
        )  # fmt: skip
        plan = self._add_resource(
            _Resource("AWS", self.aws_sgd, "sp-ppp-1y-2025", "1-year Compute Savings Plan",
                      "Savings Plans for Compute", "Commitment", "global", "prod", "normal",
                      scenario.project_id)
        )  # fmt: skip
        amortization = _cents(scenario.monthly_amortization)
        core_list = 4_100_00
        for index, period in enumerate(self.periods):
            other = 80_000_00 + (index * 700_00) % 3_000_00
            if period == scenario.period:
                other = _cents(scenario.other_cost)
            self._emit_month(
                web, period, department,
                billed=other, effective=other, list_cost=other, quantity_h=other * 2,
            )  # fmt: skip
            if period < scenario.period:
                self._emit_month(
                    core, period, department, billed=core_list, effective=core_list,
                    list_cost=core_list, quantity_h=core_list * 2,
                )  # fmt: skip
            else:
                # Covered usage: nothing on the invoice, amortized cost on the row.
                self._emit_month(
                    core, period, department, billed=0, effective=amortization,
                    list_cost=core_list, quantity_h=core_list * 2,
                )  # fmt: skip
        upfront = _cents(scenario.upfront_purchase)
        self._emit(
            plan, date(2025, 7, 1), scenario.period, category="purchase", quantity_h=0,
            billed=upfront, effective=0, list_cost=0, department_code=department,
        )  # fmt: skip
        for period in self.periods:
            if period >= scenario.period:
                self.commitments.append(
                    (period, "AWS", "sp-ppp-1y-2025", "savings_plan", self.aws_sgd.account_id,
                     "2025-07-01", "2026-06-30", "3000.00", "3000.00", "100.00", "4.90", "SGD")
                )  # fmt: skip

    def _optimization_scenarios(self) -> None:
        ending = scenarios.ENDING_PROJECT
        usd_account = next(a for a in self.accounts if a.provider == "AWS" and a.currency == "USD")
        batch = self._add_resource(
            _Resource("AWS", usd_account, "i-gen-batch", "Genomics batch compute",
                      "Amazon EC2", "Hrs", "ap-southeast-1", "dev", "normal", ending.project_id)
        )  # fmt: skip
        scratch = self._add_resource(
            _Resource("AWS", usd_account, "vol-gen-scratch", "Genomics scratch volume",
                      "Amazon S3", "GB-Mo", "ap-southeast-1", "dev", "normal", ending.project_id)
        )  # fmt: skip
        critical = scenarios.CRITICAL_RESOURCE
        database = self._add_resource(
            _Resource("AWS", self.aws_sgd, critical.resource_id, "Triage primary database",
                      "Amazon RDS", "Hrs", "ap-southeast-1", "prod", "critical",
                      critical.project_id)
        )  # fmt: skip
        for period in self.periods:
            self._emit_month(
                batch,
                period,
                ending.department_code,
                billed=12_000_00,
                effective=12_000_00,
                list_cost=12_000_00,
                quantity_h=6_250_000,
            )
            self._emit_month(
                scratch,
                period,
                ending.department_code,
                billed=450_00,
                effective=450_00,
                list_cost=450_00,
                quantity_h=1_800_000,
            )
            self._emit_month(
                database,
                period,
                critical.department_code,
                billed=18_000_00,
                effective=18_000_00,
                list_cost=18_000_00,
                quantity_h=74_400,
            )
        self.recommendations.extend(
            [
                (ending.recommendation_id, "aws_cost_optimization_hub", "AWS",
                 usd_account.account_id, "i-gen-batch", ending.project_id, "commitment",
                 "Purchase a 1-year Compute Savings Plan", "On-demand, 8 x m6i.2xlarge",
                 "1-year Compute Savings Plan, no upfront", "64.00", "2900.00", "USD",
                 ending.commitment_term_months, "2026-06-15", "open"),
                ("REC-0103-IDLE", "aws_cost_optimization_hub", "AWS", usd_account.account_id,
                 "vol-gen-scratch", ending.project_id, "idle_cleanup",
                 "Delete the unattached scratch volume", "18 TB gp3, unattached for 45 days",
                 "Deleted after snapshot", "0.00", "450.00", "USD", "", "2026-06-15", "open"),
                (critical.recommendation_id, "aws_cost_optimization_hub", "AWS",
                 self.aws_sgd.account_id, critical.resource_id, critical.project_id, "rightsize",
                 "Downsize the database instance", "db.r5.4xlarge", "db.r5.2xlarge", "31.00",
                 str(critical.estimated_monthly_savings), "SGD", "", "2026-06-15", "open"),
            ]
        )  # fmt: skip

    def _flat_project(
        self, project_id: str, resource_id: str, service: str, monthly: int
    ) -> _Resource:
        resource = self._add_resource(
            _Resource("AWS", self.aws_sgd, resource_id, resource_id, service, "Hrs",
                      "ap-southeast-1", "prod", "normal", project_id)
        )  # fmt: skip
        department = self._department_of(project_id)
        for period in self.periods:
            self._emit_month(resource, period, department, billed=monthly, effective=monthly,
                             list_cost=monthly, quantity_h=monthly * 2)  # fmt: skip
        return resource

    def _shared_and_unknown(self) -> None:
        gateway = self._add_resource(
            _Resource("AWS", self.aws_shared, "tgw-shared-network", "Shared transit gateway",
                      "AWS Transit Gateway", "Hrs", "ap-southeast-1", "prod", "high",
                      "PRJ-SHARED-NET")
        )  # fmt: skip
        orphan = self._add_resource(
            _Resource("AWS", self.aws_shared, "i-0unknown01", "Untagged instance",
                      "Amazon EC2", "Hrs", "ap-southeast-1", "prod", "normal", None)
        )  # fmt: skip
        daily = 400_00
        first_share = daily * 60 // 100
        for period in self.periods:
            for day in _days(period):
                # One source charge allocated 60/40: two rows that sum back to 400.00.
                self._emit(gateway, day, period, category="usage", quantity_h=1_440,
                           billed=first_share, effective=first_share, list_cost=first_share,
                           department_code="GSS-INFR", allocation_id="alloc-net-gss",
                           allocation_pct="60.00")  # fmt: skip
                self._emit(gateway, day, period, category="usage", quantity_h=960,
                           billed=daily - first_share, effective=daily - first_share,
                           list_cost=daily - first_share, department_code="RGH-CLIN",
                           allocation_id="alloc-net-rgh", allocation_pct="40.00")  # fmt: skip
                self._emit(orphan, day, period, category="usage", quantity_h=2_400,
                           billed=120_00, effective=120_00, list_cost=120_00,
                           department_code=None, tag_status="missing")  # fmt: skip

    def build_background(self) -> None:
        by_provider: dict[str, list[_Account]] = defaultdict(list)
        for account in self.accounts:
            if account not in (self.aws_sgd, self.aws_shared):
                by_provider[account.provider].append(account)
        fixed = {
            "PRJ-0101", "PRJ-0102", "PRJ-0103", "PRJ-0104",
            "PRJ-0105", "PRJ-0106", "PRJ-SHARED-NET",
        }  # fmt: skip
        period_count = len(self.periods)
        for project in self.projects:
            if project.project_id in fixed:
                continue
            rng = random.Random(f"{self.config.seed}:{project.project_id}")
            for number in range(rng.randint(2, 6)):
                provider = rng.choices(ALL_PROVIDERS, weights=(60, 25, 15))[0]
                account = rng.choice(by_provider[provider])
                service, unit, price, region = rng.choice(SERVICES[provider])
                environment = "prod" if rng.random() < 0.55 else rng.choice(("dev", "staging"))
                criticality = (
                    rng.choices(("normal", "high", "critical"), weights=(60, 30, 10))[0]
                    if environment == "prod"
                    else "normal"
                )
                slug = project.project_id.lower().replace("prj-", "p")
                resource = self._add_resource(
                    _Resource(provider, account, f"{slug}-r{number + 1}",
                              f"{project.name} {service} {number + 1}", service, unit, region,
                              environment, criticality, project.project_id)
                )  # fmt: skip
                base = 24 * rng.randint(1, 10) if unit == "Hrs" else rng.randint(200, 20_000) / 30
                growth = rng.uniform(-0.01, 0.03)
                step_at = rng.randrange(period_count) if rng.random() < 0.25 else None
                step_factor = rng.uniform(1.2, 1.6)
                covered_from = (
                    rng.randrange(period_count)
                    if provider != "ONPREM" and unit == "Hrs" and rng.random() < 0.3
                    else None
                )
                first = rng.randrange(1, period_count - 2) if rng.random() < 0.1 else 0
                for index in range(first, period_count):
                    period = self.periods[index]
                    level = base * (1 + growth) ** index
                    if step_at is not None and index >= step_at:
                        level *= step_factor
                    covered = covered_from is not None and index >= covered_from
                    for day in _days(period):
                        weekday = 0.85 if environment != "prod" and day.weekday() >= 5 else 1.0
                        quantity_h = int(round(level * weekday * rng.uniform(0.97, 1.03) * 100))
                        list_cost = (quantity_h * price + 5_000) // 10_000
                        effective = (list_cost * 7_200 + 5_000) // 10_000 if covered else list_cost
                        self._emit(
                            resource,
                            day,
                            period,
                            category="usage",
                            quantity_h=quantity_h,
                            billed=effective,
                            effective=effective,
                            list_cost=list_cost,
                            department_code=project.department_code,
                        )
                if rng.random() < 0.12:
                    self._random_recommendation(rng, resource, base * price / 10_000 * 30)

    def _random_recommendation(
        self, rng: random.Random, resource: _Resource, monthly: float
    ) -> None:
        kind = rng.choice(("rightsize", "idle_cleanup", "commitment"))
        if resource.provider == "ONPREM":
            return
        source = "aws_cost_optimization_hub" if resource.provider == "AWS" else "azure_advisor"
        action = {
            "rightsize": "Downsize to the next smaller instance size",
            "idle_cleanup": "Stop or delete the idle resource",
            "commitment": "Purchase a 1-year commitment for steady usage",
        }[kind]
        savings = monthly * {"rightsize": 0.35, "idle_cleanup": 0.9, "commitment": 0.25}[kind]
        self.recommendations.append(
            (f"REC-{resource.resource_id.upper()}", source, resource.provider,
             resource.account.account_id, resource.resource_id, resource.project_id, kind, action,
             "current configuration", "recommended configuration",
             f"{rng.uniform(8, 45):.2f}", f"{savings:.2f}", resource.account.currency,
             12 if kind == "commitment" else "", "2026-06-15", "open")
        )  # fmt: skip

    def build_org_commitments(self) -> None:
        rng = random.Random(f"{self.config.seed}:commitments")
        for period in self.periods:
            committed = 42_000.0
            utilization = rng.uniform(96.5, 99.5)
            self.commitments.append(
                (period, "AWS", "sp-org-compute-3y", "savings_plan", "payer", "2024-01-01",
                 "2026-12-31", f"{committed:.2f}", f"{committed * utilization / 100:.2f}",
                 f"{utilization:.2f}", f"{rng.uniform(61, 68):.2f}", "USD")
            )  # fmt: skip
            self.commitments.append(
                (period, "AZURE", "ri-org-vm-1y", "reservation", "enrollment", "2025-10-01",
                 "2026-09-30", "9500.00", f"{9500 * rng.uniform(0.9, 0.99):.2f}",
                 f"{rng.uniform(90, 99):.2f}", f"{rng.uniform(40, 52):.2f}", "SGD")
            )  # fmt: skip


# ------------------------------------------------------------------------- loading

_FACT_COLUMNS = {
    "fact_key": "BIGINT",
    "usage_date": "DATE",
    "billing_period": "VARCHAR",
    "date_key": "INTEGER",
    "provider": "VARCHAR",
    "account_key": "BIGINT",
    "resource_key": "BIGINT",
    "project_key": "BIGINT",
    "application_key": "BIGINT",
    "cost_center_key": "BIGINT",
    "service": "VARCHAR",
    "charge_category": "VARCHAR",
    "original_billing_period": "VARCHAR",
    "currency": "VARCHAR",
    "usage_quantity": "DECIMAL(18,2)",
    "usage_unit": "VARCHAR",
    "billed_cost": "DECIMAL(18,2)",
    "effective_cost": "DECIMAL(18,2)",
    "list_cost": "DECIMAL(18,2)",
    "source_record_id": "VARCHAR",
    "allocation_id": "VARCHAR",
    "allocation_pct": "DECIMAL(5,2)",
    "tag_status": "VARCHAR",
    "source_system": "VARCHAR",
    "batch_id": "VARCHAR",
    "close_version": "INTEGER",
}


def _load(
    con: duckdb.DuckDBPyConnection,
    workdir: Path,
    table: str,
    columns: dict[str, str],
    rows: list[tuple] | None = None,
    csv_path: Path | None = None,
) -> None:
    if csv_path is None:
        csv_path = workdir / f"{table}.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            csv.writer(handle).writerows(rows or [])
    spec = ", ".join(f"'{name}': '{kind}'" for name, kind in columns.items())
    con.execute(
        f"CREATE TABLE {SCHEMA}.{table} AS SELECT * FROM read_csv("
        f"'{csv_path.as_posix()}', header=false, nullstr='', columns={{{spec}}})"
    )


def _dimension_rows(builder: _Builder) -> dict[str, tuple[dict[str, str], list[tuple]]]:
    providers = {
        "AWS": "Amazon Web Services",
        "AZURE": "Microsoft Azure",
        "ONPREM": "On-premises private cloud",
    }
    first, _ = month_bounds(builder.periods[0])
    _, after_last = month_bounds(builder.periods[-1])
    dates = []
    current = first
    while current < after_last:
        dates.append(
            (int(f"{current:%Y%m%d}"), current.isoformat(), current.year, current.month,
             current.day, f"{current:%Y-%m}")
        )  # fmt: skip
        current = date.fromordinal(current.toordinal() + 1)

    cost_centers = [
        (UNKNOWN_KEY, "UNKNOWN", "UNKNOWN", "Unknown", "UNK", "Unknown", "UNK", "Unknown",
         "1900-01-01", "", True)
    ]  # fmt: skip
    for code, info in builder.departments.items():
        cost_centers.append(
            (stable_key("cost_center", code), info["cost_center"], code, info["department_name"],
             info["institution_code"], info["institution_name"], info["cluster_code"],
             CLUSTERS[info["cluster_code"]], "2021-01-01", "", True)
        )  # fmt: skip

    institution_names = {code: name for code, name, *_ in INSTITUTIONS}
    projects = [
        (UNKNOWN_KEY, "UNKNOWN", "Unknown", "", "UNK", "Unknown", "UNKNOWN", "", "", "unknown")
    ]
    applications = [(UNKNOWN_KEY, "UNKNOWN", "Unknown", "Unknown", "")]
    for project in builder.projects:
        projects.append(
            (stable_key("project", project.project_id), project.project_id, project.name,
             "|".join(project.aliases), project.institution,
             institution_names[project.institution], project.department_code,
             project.start_date, project.end_date or "",
             "ending" if project.end_date else "active")
        )  # fmt: skip
        applications.append(
            (stable_key("application", project.project_id),
             project.project_id.replace("PRJ", "APP"), project.name, project.name,
             f"E{stable_key('owner', project.project_id) % 90000 + 10000}")
        )  # fmt: skip

    return {
        "dim_date": (
            {"date_key": "INTEGER", "calendar_date": "DATE", "year": "INTEGER",
             "month": "INTEGER", "day": "INTEGER", "billing_period": "VARCHAR"},
            dates,
        ),
        "dim_provider": (
            {"provider_key": "BIGINT", "provider": "VARCHAR", "provider_name": "VARCHAR"},
            [(stable_key("provider", code), code, name) for code, name in providers.items()],
        ),
        "dim_account": (
            {"account_key": "BIGINT", "provider": "VARCHAR", "account_id": "VARCHAR",
             "account_name": "VARCHAR", "billing_currency": "VARCHAR"},
            [
                (stable_key("account", a.provider, a.account_id), a.provider, a.account_id,
                 a.account_name, a.currency)
                for a in builder.accounts
            ],
        ),
        "dim_resource": (
            {"resource_key": "BIGINT", "provider": "VARCHAR", "account_id": "VARCHAR",
             "resource_id": "VARCHAR", "resource_name": "VARCHAR", "service": "VARCHAR",
             "region": "VARCHAR", "environment": "VARCHAR", "criticality": "VARCHAR",
             "valid_from": "DATE", "valid_to": "DATE", "is_current": "BOOLEAN"},
            [
                (stable_key("resource", r.provider, r.resource_id), r.provider,
                 r.account.account_id, r.resource_id, r.name, r.service, r.region,
                 r.environment, r.criticality, "2021-01-01", "", True)
                for r in builder.resources
            ],
        ),
        "dim_project": (
            {"project_key": "BIGINT", "project_id": "VARCHAR", "project_name": "VARCHAR",
             "aliases": "VARCHAR", "institution_code": "VARCHAR", "institution_name": "VARCHAR",
             "owning_department_code": "VARCHAR", "start_date": "DATE", "end_date": "DATE",
             "lifecycle_status": "VARCHAR"},
            projects,
        ),
        "dim_application": (
            {"application_key": "BIGINT", "application_id": "VARCHAR",
             "application_name": "VARCHAR", "business_service": "VARCHAR",
             "owner_employee_id": "VARCHAR"},
            applications,
        ),
        "dim_cost_center": (
            {"cost_center_key": "BIGINT", "cost_center": "VARCHAR", "department_code": "VARCHAR",
             "department_name": "VARCHAR", "institution_code": "VARCHAR",
             "institution_name": "VARCHAR", "cluster_code": "VARCHAR", "cluster_name": "VARCHAR",
             "valid_from": "DATE", "valid_to": "DATE", "is_current": "BOOLEAN"},
            cost_centers,
        ),
    }  # fmt: skip


_SERVING_VIEW = f"""
CREATE VIEW {SCHEMA}.vw_finops_cost AS
SELECT
  f.fact_key, f.usage_date, f.billing_period, f.provider,
  a.account_id, a.account_name,
  r.resource_id, r.resource_name, r.region, r.environment, r.criticality,
  p.project_id, p.project_name, p.institution_code,
  c.cost_center, c.department_code, c.department_name, c.cluster_code,
  f.service, f.charge_category, f.original_billing_period,
  '{REPORTING_CURRENCY}' AS currency,
  f.usage_quantity, f.usage_unit,
  CAST(ROUND(f.billed_cost * x.rate, 2) AS DECIMAL(18,2)) AS billed_cost,
  CAST(ROUND(f.effective_cost * x.rate, 2) AS DECIMAL(18,2)) AS effective_cost,
  CAST(ROUND(f.list_cost * x.rate, 2) AS DECIMAL(18,2)) AS list_cost,
  f.currency AS source_currency, x.rate AS fx_rate,
  f.billed_cost AS source_billed_cost, f.effective_cost AS source_effective_cost,
  f.list_cost AS source_list_cost,
  f.source_record_id, f.allocation_id, f.allocation_pct, f.tag_status
FROM {SCHEMA}.fact_finops_cost f
JOIN {SCHEMA}.dim_account a ON a.account_key = f.account_key
JOIN {SCHEMA}.dim_resource r ON r.resource_key = f.resource_key
JOIN {SCHEMA}.dim_project p ON p.project_key = f.project_key
JOIN {SCHEMA}.dim_cost_center c ON c.cost_center_key = f.cost_center_key
LEFT JOIN {SCHEMA}.ref_fx_rate x
  ON x.billing_period = f.billing_period AND x.from_currency = f.currency
"""

SERVING_VIEW = _SERVING_VIEW  # also created by finops_agent.ingestion.register

# A row without a rate would drop out of every SGD total, so the build stops.
_MISSING_RATES = f"""
SELECT COUNT(*) FROM {SCHEMA}.fact_finops_cost f
LEFT JOIN {SCHEMA}.ref_fx_rate x
  ON x.billing_period = f.billing_period AND x.from_currency = f.currency
WHERE x.rate IS NULL
"""


def _convert(table: str, period_sql: str, money_columns: tuple[str, ...]) -> str:
    """SQL that builds ``table`` in SGD from ``{table}_source``, keeping the source values."""
    converted = ", ".join(
        f"CAST(ROUND(s.{column} * x.rate, 2) AS DECIMAL(18,2)) AS {column}, "
        f"s.{column} AS source_{column}"
        for column in money_columns
    )
    return (
        f"CREATE TABLE {SCHEMA}.{table} AS SELECT "
        f"s.* EXCLUDE ({', '.join(money_columns)}, currency), {converted}, "
        f"'{REPORTING_CURRENCY}' AS currency, s.currency AS source_currency, x.rate AS fx_rate "
        f"FROM {SCHEMA}.{table}_source s LEFT JOIN {SCHEMA}.ref_fx_rate x "
        f"ON x.billing_period = {period_sql} AND x.from_currency = s.currency"
    )


# The daily aggregate, without its target: the billing import (finops_agent.ingestion)
# rebuilds one provider's month with the same SELECT and a WHERE clause.
DAILY_AGGREGATE_SELECT = f"""
SELECT
  usage_date, billing_period, provider, account_id, project_id, department_code,
  cluster_code, service, environment, charge_category, currency,
  SUM(usage_quantity) AS usage_quantity,
  SUM(billed_cost) AS billed_cost,
  SUM(effective_cost) AS effective_cost,
  SUM(list_cost) AS list_cost
FROM {SCHEMA}.vw_finops_cost
"""
_DAILY_AGGREGATE = f"CREATE TABLE {SCHEMA}.agg_daily_cost AS {DAILY_AGGREGATE_SELECT} GROUP BY ALL"


def gold_version(path: Path | str) -> str | None:
    """The generator version recorded in a Gold file; None if there is no file.

    A file from an older generator fails questions about newer scenarios, so
    callers rebuild when this differs from ``GOLD_MODEL_VERSION``.
    """
    path = Path(path)
    if not path.exists():
        return None
    try:
        with duckdb.connect(str(path), read_only=True) as con:
            row = con.execute(
                "SELECT max(gold_model_version) FROM gold.gold_publications"
            ).fetchone()
    except duckdb.Error:
        return "unreadable"
    return row[0] if row and row[0] else "unknown"


def holds_ingested_data(path: Path | str) -> bool:
    """True if any month in the file was loaded from a real billing export."""
    path = Path(path)
    if not path.exists():
        return False
    try:
        with duckdb.connect(str(path), read_only=True) as con:
            row = con.execute(
                "SELECT COUNT(*) FROM gold.gold_publications "
                "WHERE starts_with(gold_model_version, ?)",
                [INGESTED_MODEL_PREFIX],
            ).fetchone()
    except duckdb.Error:
        # Unreadable is not proof of synthetic data: leave the file alone.
        return True
    return bool(row and row[0])


def build_gold(path: Path | str, config: GoldConfig | None = None) -> GoldSummary:
    """Generate the synthetic Gold layer into a new DuckDB file at ``path``."""
    config = config or GoldConfig()
    path = Path(path)
    if path.stem.lower() == "gold":
        # DuckDB names a database after its file, and the tables live in a schema
        # called "gold": with both named gold, "gold.table" is ambiguous.
        raise ValueError('The Gold file cannot be named "gold": use e.g. small.duckdb')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()

    builder = _Builder(config)
    builder.build_org()
    builder.build_accounts()
    builder.build_projects()

    with tempfile.TemporaryDirectory(prefix="finops-gold-") as temp:
        workdir = Path(temp)
        fact_csv = workdir / "fact_finops_cost.csv"
        with fact_csv.open("w", newline="", encoding="utf-8") as handle:
            builder._fact_writer = csv.writer(handle)
            builder.build_scenarios()
            builder.build_background()
        builder.build_org_commitments()

        con = duckdb.connect(str(path))
        try:
            con.execute(f"CREATE SCHEMA {SCHEMA}")
            for table, (columns, rows) in _dimension_rows(builder).items():
                _load(con, workdir, table, columns, rows)
            _load(con, workdir, "fact_finops_cost", _FACT_COLUMNS, csv_path=fact_csv)
            # Rates for every month that has a bill or a recommendation (those can be
            # dated after the last closed month), for every currency in use.
            currencies = sorted({a.currency for a in builder.accounts} | {REPORTING_CURRENCY})
            rate_periods = period_range(builder.periods[0], shift_period(builder.periods[-1], 12))
            _load(con, workdir, "ref_fx_rate", {
                "billing_period": "VARCHAR", "from_currency": "VARCHAR",
                "to_currency": "VARCHAR", "rate": "DECIMAL(10,4)", "rate_source": "VARCHAR",
            }, [
                (period, currency, REPORTING_CURRENCY, f"{fx_rate_to_sgd(currency, period):.4f}",
                 FX_RATE_SOURCE)
                for period in rate_periods
                for currency in currencies
            ])  # fmt: skip
            missing = con.execute(_MISSING_RATES).fetchone()[0]
            if missing:
                raise ValueError(f"{missing} cost rows have no exchange rate")
            con.execute(_SERVING_VIEW)
            con.execute(_DAILY_AGGREGATE)

            # Budgets are set in SGD, from the project's run rate converted month by month.
            budgets = []
            for position, project in enumerate(builder.projects):
                by_period: dict[str, Decimal] = defaultdict(Decimal)
                for (project_id, period, currency), cents in builder.monthly_effective.items():
                    if project_id == project.project_id:
                        by_period[period] += to_sgd(Decimal(cents) / 100, currency, period)
                if not by_period:
                    continue
                average = sum(by_period.values()) / len(by_period)
                # Every seventh project is budgeted below its run rate.
                factor = 0.92 if position % 7 == 3 else 1.05
                amount = round(float(average) * factor, -2)
                for period in builder.periods:
                    budgets.append(
                        (period, project.project_id, project.department_code,
                         REPORTING_CURRENCY, "effective_cost", f"{amount:.2f}")
                    )  # fmt: skip
            _load(con, workdir, "ref_budget", {
                "billing_period": "VARCHAR", "project_id": "VARCHAR",
                "department_code": "VARCHAR", "currency": "VARCHAR", "cost_basis": "VARCHAR",
                "budget_amount": "DECIMAL(18,2)",
            }, budgets)  # fmt: skip
            _load(con, workdir, "vendor_recommendation_source", {
                "recommendation_id": "VARCHAR", "source": "VARCHAR", "provider": "VARCHAR",
                "account_id": "VARCHAR", "resource_id": "VARCHAR", "project_id": "VARCHAR",
                "recommendation_type": "VARCHAR", "recommended_action": "VARCHAR",
                "current_configuration": "VARCHAR", "recommended_configuration": "VARCHAR",
                "utilization_p95_pct": "DECIMAL(5,2)",
                "estimated_monthly_savings": "DECIMAL(18,2)", "currency": "VARCHAR",
                "commitment_term_months": "INTEGER", "generated_date": "DATE",
                "status": "VARCHAR",
            }, builder.recommendations)  # fmt: skip
            _load(con, workdir, "ref_commitment_coverage_source", {
                "billing_period": "VARCHAR", "provider": "VARCHAR", "commitment_id": "VARCHAR",
                "commitment_type": "VARCHAR", "scope_account_id": "VARCHAR",
                "term_start": "DATE", "term_end": "DATE", "committed_amount": "DECIMAL(18,2)",
                "used_amount": "DECIMAL(18,2)", "utilization_pct": "DECIMAL(5,2)",
                "coverage_pct": "DECIMAL(5,2)", "currency": "VARCHAR",
            }, builder.commitments)  # fmt: skip
            # Vendor estimates use the rate of the month they were generated in.
            con.execute(_convert(
                "vendor_recommendation", "strftime(s.generated_date, '%Y-%m')",
                ("estimated_monthly_savings",),
            ))  # fmt: skip
            con.execute(_convert(
                "ref_commitment_coverage", "s.billing_period", ("committed_amount", "used_amount"),
            ))  # fmt: skip
            for table in ("vendor_recommendation", "ref_commitment_coverage"):
                missing = con.execute(
                    f"SELECT COUNT(*) FROM {SCHEMA}.{table} WHERE fx_rate IS NULL"
                ).fetchone()[0]
                if missing:
                    raise ValueError(f"{missing} rows of {table} have no exchange rate")
            # Published one business day after close, inside the two-day target.
            publications = [
                (provider, period, close_date(provider, period).isoformat(),
                 add_business_days(close_date(provider, period), 1).isoformat(),
                 f"snap-{provider.lower()}-{period}",
                 1, GOLD_MODEL_VERSION)
                for provider in ALL_PROVIDERS
                for period in builder.periods
            ]  # fmt: skip
            _load(con, workdir, "gold_publications", {
                "provider": "VARCHAR", "billing_period": "VARCHAR", "close_date": "DATE",
                "published_date": "DATE", "snapshot_id": "VARCHAR", "close_version": "INTEGER",
                "gold_model_version": "VARCHAR",
            }, publications)  # fmt: skip

            summary = GoldSummary(path=path)
            tables = con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = ? AND table_type = 'BASE TABLE' ORDER BY 1",
                [SCHEMA],
            ).fetchall()
            for (table,) in tables:
                summary.row_counts[table] = con.execute(
                    f"SELECT COUNT(*) FROM {SCHEMA}.{table}"
                ).fetchone()[0]
        finally:
            con.close()
    return summary
