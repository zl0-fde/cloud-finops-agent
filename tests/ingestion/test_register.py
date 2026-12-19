"""From an empty Gold file to answered questions, with reference data from CSV files."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from test_loader import june_row, write_focus, write_invoices

from finops_agent.identity.seed import ADMIN
from finops_agent.ingestion import load_month
from finops_agent.ingestion.__main__ import main as cli
from finops_agent.ingestion.loader import IngestionError
from finops_agent.ingestion.register import init_gold, load_register
from finops_agent.runtime.local import build_local_runtime


def write(path: Path, text: str) -> Path:
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


@pytest.fixture
def register_files(tmp_path):
    departments = write(tmp_path / "departments.csv", """
department_code,department_name,cost_center,institution_code,institution_name,cluster_code,cluster_name
RAD,Radiology,CC-100,HOSP1,General Hospital,CEN,Central Cluster
LAB,Laboratory,CC-200,HOSP1,General Hospital,CEN,Central Cluster
""")  # fmt: skip
    projects = write(tmp_path / "projects.csv", """
project_id,project_name,owning_department_code,start_date,aliases
PRJ-0102,Imaging Archive,RAD,2024-01-01,PACS|image archive
PRJ-0200,Lab Results Portal,LAB,2025-03-01,
PRJ-SHARED-NET,Shared Network,RAD,2023-01-01,
""")  # fmt: skip
    budgets = write(tmp_path / "budgets.csv", """
billing_period,project_id,budget_amount
2026-06,PRJ-0102,1000
2026-06,PRJ-0200,500
""")  # fmt: skip
    return departments, projects, budgets


def test_real_data_from_an_empty_file_to_an_answer(tmp_path, register_files):
    departments, projects, budgets = register_files
    gold = init_gold(tmp_path / "data" / "finops.duckdb")
    report = load_register(gold, departments=departments, projects=projects, budgets=budgets)
    assert report.errors == [] and report.applied
    assert (report.departments, report.projects, report.budgets) == (2, 3, 2)

    rows = [
        june_row(SubAccountId="111122223333", BillingCurrency="SGD", BilledCost="800",
                 EffectiveCost="800", ResourceId="i-1"),
        june_row(SubAccountId="111122223333", BillingCurrency="SGD", BilledCost="300",
                 EffectiveCost="300", ResourceId="i-2",
                 Tags=json.dumps({"project": "PRJ-0200"})),
        june_row(SubAccountId="111122223333", BillingCurrency="SGD", BilledCost="100",
                 EffectiveCost="100", ResourceId="tgw-1",
                 Tags=json.dumps({"project": "PRJ-SHARED-NET"})),
    ]  # fmt: skip
    export = write_focus(tmp_path / "aws.csv", rows)
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "SGD", "1200")])
    loaded = load_month(gold, provider="AWS", period="2026-06", exports=[export],
                        invoices=invoices, as_of=date(2026, 7, 22))  # fmt: skip
    assert loaded.errors == [] and loaded.published

    with build_local_runtime(gold, as_of="2026-07-22") as runtime:
        response = runtime.service.ask(
            runtime.token_for(ADMIN), "How much did the Imaging Archive spend in June 2026?"
        )
        assert (response.status, response.outcome) == ("completed", "answered"), response.answer
        assert "SGD 800.00" in response.answer
        allocation = runtime.service.ask(
            runtime.token_for(ADMIN), "What is the fully loaded cost of PRJ-0102 in June 2026?"
        )
        # 100 of shared cost, split 800:300 between the two projects.
        assert "SGD 872.73" in allocation.answer, allocation.answer


def test_register_errors_change_nothing(tmp_path, register_files):
    departments, _, _ = register_files
    gold = init_gold(tmp_path / "finops.duckdb")
    before = gold.read_bytes()
    projects = write(tmp_path / "bad_projects.csv", """
project_id,project_name,owning_department_code,start_date
PRJ-0102,Imaging Archive,XRAY,2024-01-01
PRJ-0102,Duplicate,RAD,2024-01-01
UNKNOWN,Reserved,RAD,2024-01-01
PRJ-0300,Bad Date,RAD,01/02/2024
""")  # fmt: skip
    report = load_register(gold, departments=departments, projects=projects)
    assert {issue.code for issue in report.errors} == {
        "unknown_department", "duplicate_project", "reserved_id", "bad_date",
    }  # fmt: skip
    assert not report.applied and gold.read_bytes() == before


def test_budgets_must_be_in_the_reporting_currency(tmp_path, register_files):
    departments, projects, _ = register_files
    gold = init_gold(tmp_path / "finops.duckdb")
    budgets = write(tmp_path / "usd.csv", """
billing_period,project_id,budget_amount,currency
2026-06,PRJ-0102,1000,USD
2026-13,PRJ-0102,10,SGD
""")  # fmt: skip
    report = load_register(gold, departments=departments, projects=projects, budgets=budgets)
    assert {issue.code for issue in report.errors} == {"wrong_currency", "bad_period"}


def test_a_project_leaving_the_register_sends_its_cost_to_unknown(tmp_path, register_files):
    departments, projects, _ = register_files
    gold = init_gold(tmp_path / "finops.duckdb")
    load_register(gold, departments=departments, projects=projects)
    export = write_focus(tmp_path / "aws.csv", [
        june_row(BillingCurrency="SGD", BilledCost="5", EffectiveCost="5",
                 Tags=json.dumps({"project": "PRJ-0200"}))
    ])  # fmt: skip
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "SGD", "5")])
    assert load_month(gold, provider="AWS", period="2026-06", exports=[export],
                      invoices=invoices, as_of=date(2026, 7, 22)).published  # fmt: skip

    fewer = write(tmp_path / "fewer.csv", """
project_id,project_name,owning_department_code,start_date
PRJ-0102,Imaging Archive,RAD,2024-01-01
""")  # fmt: skip
    assert load_register(gold, departments=departments, projects=fewer).applied
    with duckdb.connect(str(gold), read_only=True) as con:
        assert con.execute(
            "SELECT project_id, department_code, SUM(billed_cost) FROM gold.agg_daily_cost "
            "GROUP BY ALL"
        ).fetchall() == [("UNKNOWN", "UNKNOWN", Decimal("5.00"))]


def test_init_refuses_an_existing_file_and_the_cli_reads_the_gold_path(
    tmp_path, register_files, monkeypatch, capsys
):
    departments, projects, budgets = register_files
    gold = tmp_path / "finops.duckdb"
    monkeypatch.setenv("FINOPS_GOLD_PATH", str(gold))
    assert cli(["init"]) == 0
    with pytest.raises(IngestionError, match="already exists"):
        init_gold(gold)
    assert cli(["register", "--departments", str(departments), "--projects", str(projects),
                "--budgets", str(budgets)]) == 0  # fmt: skip
    assert cli(["register", "--departments", str(departments),
                "--projects", str(tmp_path / "none.csv")]) == 2  # fmt: skip
