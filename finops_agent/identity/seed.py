"""Demo users and their access grants for local runs, demos and tests.

All names are fictional. The grants mirror the people in the worked examples:
a finance analyst and a project owner who look at the same project, and a
department manager.
"""

from __future__ import annotations

from dataclasses import dataclass

from finops_agent.persistence.store import Store


@dataclass(frozen=True)
class DemoUser:
    user_id: str
    groups: tuple[str, ...]
    note: str


FINANCE_ANALYST = DemoUser("fiona.tan", ("grp-finance-nch",), "Finance analyst, NCH digital")
PROJECT_OWNER = DemoUser("omar.lim", (), "Owner of project PRJ-0102")
DEPARTMENT_MANAGER = DemoUser("mei.wong", ("grp-rgh-clinical",), "Manager, RGH clinical systems")
CLOUD_ENGINEER = DemoUser("ravi.kumar", ("grp-cloud-ops",), "Cloud engineer, three departments")
ADMIN = DemoUser("ada.admin", ("grp-finops-admin",), "FinOps platform admin")
NO_ACCESS = DemoUser("nora.new", (), "Signed in, but has no grants")

DEMO_USERS = (
    FINANCE_ANALYST,
    PROJECT_OWNER,
    DEPARTMENT_MANAGER,
    CLOUD_ENGINEER,
    ADMIN,
    NO_ACCESS,
)


def seed_access(store: Store) -> None:
    store.grant("group", "grp-finance-nch", role="finance_analyst", department_codes=("NCH-DIGI",))
    store.grant("user", "omar.lim", role="manager", project_ids=("PRJ-0102",))
    store.grant("group", "grp-rgh-clinical", role="manager", department_codes=("RGH-CLIN",))
    store.grant(
        "group",
        "grp-cloud-ops",
        role="cloud_engineer",
        department_codes=("RGH-CLIN", "EBH-CLIN", "GRI-RSCH"),
    )
    store.grant("group", "grp-finops-admin", role="admin", all_data=True)
