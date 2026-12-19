"""Loading FOCUS billing exports into Gold, with checks and reconciliation.

The exports are written here from the synthetic Gold data (or by hand), so the
expected totals are known without the loader under test.
"""

from __future__ import annotations

import csv
import hashlib
import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

from finops_agent.api.serve import ensure_gold
from finops_agent.contracts import QuerySpec
from finops_agent.ingestion import IngestionSettings, load_month
from finops_agent.ingestion.__main__ import main as cli
from finops_agent.query_service.executor import DuckDBExecutor
from finops_agent.query_service.service import QueryService
from finops_agent.synthetic.gold import holds_ingested_data

FOCUS_HEADER = [
    "BillingAccountId", "BillingAccountName", "SubAccountId", "SubAccountName",
    "BillingCurrency", "BillingPeriodStart", "BillingPeriodEnd", "ChargePeriodStart",
    "ChargePeriodEnd", "ChargeCategory", "ChargeClass", "BilledCost", "EffectiveCost",
    "ListCost", "ConsumedQuantity", "ConsumedUnit", "ServiceName", "ResourceId",
    "ResourceName", "RegionId", "Tags",
]  # fmt: skip
AFTER_JUNE_CLOSE = date(2026, 7, 22)
AFTER_MAY_CLOSE = date(2026, 6, 22)


@pytest.fixture
def gold(gold_path, tmp_path) -> Path:
    path = tmp_path / "small.duckdb"
    shutil.copy2(gold_path, path)
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def export_from_gold(gold: Path, provider: str, period: str, out: Path) -> Path:
    """A FOCUS export of one Gold month, one row per Gold fact row, in source currency."""
    with duckdb.connect(str(gold), read_only=True) as con:
        rows = con.execute(
            """
            SELECT 'payer-' || v.provider, v.account_id, v.account_name, v.source_currency,
                   v.usage_date, v.charge_category, v.original_billing_period,
                   v.source_billed_cost, v.source_effective_cost, v.source_list_cost,
                   v.usage_quantity, v.usage_unit, v.service, v.resource_id, v.resource_name,
                   v.region, v.project_id, v.environment, v.criticality
            FROM gold.vw_finops_cost v WHERE v.provider = ? AND v.billing_period = ?
            ORDER BY v.fact_key
            """,
            [provider, period],
        ).fetchall()
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(FOCUS_HEADER)
        for (payer, account, name, currency, day, category, original, billed, effective,
             list_cost, quantity, unit, service, resource, resource_name, region, project,
             environment, criticality) in rows:  # fmt: skip
            charge_day = f"{original}-15" if original else day.isoformat()
            tags = {"environment": environment, "criticality": criticality}
            if project != "UNKNOWN":
                tags["project"] = project
            writer.writerow([
                payer, "Payer", account, name, currency, f"{period}-01T00:00:00Z", "",
                f"{charge_day}T00:00:00Z", "", category.capitalize(),
                "Correction" if original else "", billed, effective, list_cost, quantity,
                unit, service, resource, resource_name, region, json.dumps(tags),
            ])  # fmt: skip
    return out


def invoices_from_export(export: Path, out: Path, provider: str, period: str, **changes) -> Path:
    totals: dict[tuple[str, str], Decimal] = {}
    with export.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            key = (row["BillingAccountId"], row["BillingCurrency"])
            totals[key] = totals.get(key, Decimal(0)) + Decimal(row["BilledCost"])
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["provider", "billing_account_id", "billing_period", "currency",
                         "invoice_total"])  # fmt: skip
        for (account, currency), total in sorted(totals.items()):
            total = changes.get(f"{account}/{currency}", total.quantize(Decimal("0.01")))
            if total is not None:
                writer.writerow([provider, account, period, currency, total])
    return out


def write_focus(out: Path, rows: list[dict[str, str]]) -> Path:
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FOCUS_HEADER)
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column, "") for column in FOCUS_HEADER})
    return out


def june_row(**overrides: str) -> dict[str, str]:
    row = {
        "BillingAccountId": "payer-1", "SubAccountId": "667739395721",
        "BillingCurrency": "USD", "BillingPeriodStart": "2026-06-01T00:00:00Z",
        "ChargePeriodStart": "2026-06-03T00:00:00Z", "ChargeCategory": "Usage",
        "BilledCost": "0.333333", "EffectiveCost": "0.333333", "ListCost": "0.40",
        "ConsumedQuantity": "1", "ConsumedUnit": "Hrs", "ServiceName": "Amazon EC2",
        "ResourceId": "i-0abc", "RegionId": "ap-southeast-1",
        "Tags": json.dumps({"project": "PRJ-0102", "environment": "production"}),
    }  # fmt: skip
    row.update(overrides)
    return row


def write_invoices(out: Path, lines: list[tuple[str, str, str, str, str]]) -> Path:
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["provider", "billing_account_id", "billing_period", "currency",
                         "invoice_total"])  # fmt: skip
        writer.writerows(lines)
    return out


def codes(report) -> set[str]:
    return {issue.code for issue in report.issues}


def project_totals(gold: Path, provider: str, period: str) -> dict[str, Decimal]:
    with duckdb.connect(str(gold), read_only=True) as con:
        return dict(
            con.execute(
                "SELECT coalesce(project_id, 'UNKNOWN'), SUM(effective_cost) "
                "FROM gold.agg_daily_cost WHERE provider = ? AND billing_period = ? GROUP BY 1",
                [provider, period],
            ).fetchall()
        )


# --------------------------------------------------------------------- loading


def test_reloading_a_month_from_its_focus_export_keeps_every_total(gold, tmp_path):
    before = project_totals(gold, "AWS", "2026-05")
    export = export_from_gold(gold, "AWS", "2026-05", tmp_path / "aws.csv")
    invoices = invoices_from_export(export, tmp_path / "inv.csv", "AWS", "2026-05")

    report = load_month(
        gold, provider="AWS", period="2026-05", exports=[export], invoices=invoices,
        as_of=AFTER_MAY_CLOSE,
    )  # fmt: skip

    assert report.errors == [] and report.published
    assert {line.status for line in report.reconciliation} == {"matched"}
    assert project_totals(gold, "AWS", "2026-05") == before
    assert holds_ingested_data(gold)
    with duckdb.connect(str(gold), read_only=True) as con:
        version, model = con.execute(
            "SELECT close_version, gold_model_version FROM gold.gold_publications "
            "WHERE provider = 'AWS' AND billing_period = '2026-05'"
        ).fetchone()
        assert (version, model) == (2, "focus-ingest-v1")
        # The late adjustment keeps the month it corrects.
        assert (
            con.execute(
                "SELECT COUNT(*) FROM gold.fact_finops_cost WHERE provider = 'AWS' "
                "AND billing_period = '2026-05' AND original_billing_period <> ''"
            ).fetchone()[0]
            > 0
        )
        stored = con.execute(
            "SELECT DISTINCT status FROM gold.gold_reconciliation WHERE billing_period = '2026-05'"
        ).fetchall()
        assert stored == [("matched",)]


def test_a_new_month_becomes_queryable_and_rounding_still_adds_up(gold, tmp_path, admin):
    rows = [june_row(ResourceId=resource) for resource in ("i-0abc", "i-0def", "i-0ghi")]
    export = write_focus(tmp_path / "june.csv", rows)
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "1.00")])
    service = QueryService(DuckDBExecutor(gold))
    spec = QuerySpec(metric="billed_cost", period_start="2026-06", period_end="2026-06",
                     filters={"project_id": ("PRJ-0102",), "provider": ("AWS",)})  # fmt: skip
    assert service.query_cost(admin, spec, AFTER_JUNE_CLOSE).status == "period_not_closed"

    report = load_month(
        gold, provider="AWS", period="2026-06", exports=[export], invoices=invoices,
        as_of=AFTER_JUNE_CLOSE,
    )  # fmt: skip

    assert report.errors == [], report.issues
    # 3 x 0.333333 is 0.999999: rounded per row it would be 0.99, the invoice says 1.00.
    assert report.rounding_residual == Decimal("0.01")
    # The running service sees the new file without a restart.
    result = service.query_cost(admin, spec, AFTER_JUNE_CLOSE)
    assert result.status == "ok"
    with duckdb.connect(str(gold), read_only=True) as con:
        assert con.execute(
            "SELECT SUM(source_billed_cost), COUNT(*) FROM gold.vw_finops_cost "
            "WHERE billing_period = '2026-06'"
        ).fetchone() == (Decimal("1.00"), 3)
        assert con.execute(
            "SELECT environment FROM gold.dim_resource WHERE resource_id = 'i-0abc'"
        ).fetchone() == ("production",)


def test_tag_problems_are_warnings_and_the_cost_goes_to_the_shared_pool(gold, tmp_path):
    rows = [
        june_row(BilledCost="10", EffectiveCost="10"),
        june_row(BilledCost="5", EffectiveCost="5", Tags="{}", ResourceId="i-1"),
        june_row(BilledCost="5", EffectiveCost="5", ResourceId="i-2",
                 Tags=json.dumps({"project": "PRJ-9999"})),
        june_row(BilledCost="0", EffectiveCost="0", ResourceId="i-3", Tags="not json"),
    ]  # fmt: skip
    export = write_focus(tmp_path / "june.csv", rows)
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "20")])

    report = load_month(
        gold, provider="AWS", period="2026-06", exports=[export], invoices=invoices,
        as_of=AFTER_JUNE_CLOSE,
    )  # fmt: skip

    assert report.published
    assert {"missing_project_tag", "unknown_project", "invalid_tags"} <= {
        issue.code for issue in report.warnings
    }
    assert report.tag_coverage_pct == Decimal("50.00")
    with duckdb.connect(str(gold), read_only=True) as con:
        assert dict(con.execute(
            "SELECT tag_status, SUM(source_billed_cost) FROM gold.vw_finops_cost "
            "WHERE billing_period = '2026-06' GROUP BY 1"
        ).fetchall()) == {"tagged": Decimal("10.00"), "missing": Decimal("5.00"),
                          "invalid": Decimal("5.00")}  # fmt: skip


def test_parquet_exports_with_map_tags_load_too(gold, tmp_path):
    source = write_focus(tmp_path / "june.csv", [june_row(BilledCost="7", EffectiveCost="7")])
    parquet = tmp_path / "june.parquet"
    with duckdb.connect() as con:
        con.execute(
            f"COPY (SELECT * EXCLUDE (Tags, BilledCost), CAST(BilledCost AS DOUBLE) AS BilledCost,"
            f" MAP {{'project': 'PRJ-0102'}} AS Tags FROM read_csv('{source}', all_varchar=true))"
            f" TO '{parquet}' (FORMAT parquet)"
        )
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "7")])
    report = load_month(
        gold, provider="AWS", period="2026-06", exports=[parquet], invoices=invoices,
        as_of=AFTER_JUNE_CLOSE,
    )  # fmt: skip
    assert report.errors == [] and report.tag_coverage_pct == Decimal("100.00")


def test_a_new_currency_needs_a_rate(gold, tmp_path):
    export = write_focus(tmp_path / "june.csv", [june_row(BillingCurrency="EUR")])
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "EUR", "0.33")])
    kwargs = dict(provider="AWS", period="2026-06", exports=[export], invoices=invoices,
                  as_of=AFTER_JUNE_CLOSE)  # fmt: skip
    assert "no_fx_rate" in codes(load_month(gold, **kwargs))

    rates = tmp_path / "fx.csv"
    rates.write_text("billing_period,from_currency,rate\n2026-06,EUR,1.4500\n", encoding="utf-8")
    report = load_month(gold, fx_rates=rates, **kwargs)
    assert report.errors == []
    with duckdb.connect(str(gold), read_only=True) as con:
        assert con.execute(
            "SELECT billed_cost FROM gold.vw_finops_cost WHERE billing_period = '2026-06'"
        ).fetchone() == (Decimal("0.48"),)


# ------------------------------------------------------- nothing changes on failure


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"payer-AWS/USD": Decimal("1.00")}, "reconciliation_mismatch"),
        ({"payer-AWS/USD": None}, "reconciliation_missing_invoice"),
    ],
)
def test_a_month_that_does_not_reconcile_is_not_loaded(gold, tmp_path, changes, code):
    export = export_from_gold(gold, "AWS", "2026-05", tmp_path / "aws.csv")
    invoices = invoices_from_export(export, tmp_path / "inv.csv", "AWS", "2026-05", **changes)
    before = digest(gold)

    report = load_month(
        gold, provider="AWS", period="2026-05", exports=[export], invoices=invoices,
        as_of=AFTER_MAY_CLOSE,
    )  # fmt: skip

    assert code in codes(report) and not report.published
    assert digest(gold) == before
    assert not holds_ingested_data(gold)


def test_an_invoice_without_billing_data_blocks_the_load(gold, tmp_path):
    export = write_focus(tmp_path / "june.csv", [june_row(BilledCost="1", EffectiveCost="1")])
    invoices = write_invoices(tmp_path / "inv.csv", [
        ("AWS", "payer-1", "2026-06", "USD", "1"),
        ("AWS", "payer-2", "2026-06", "USD", "50"),
        ("AZURE", "payer-1", "2026-06", "USD", "99"),  # another provider: ignored
    ])  # fmt: skip
    report = load_month(
        gold, provider="AWS", period="2026-06", exports=[export], invoices=invoices,
        as_of=AFTER_JUNE_CLOSE,
    )  # fmt: skip
    assert codes(report) == {"reconciliation_missing_billing_data"}


@pytest.mark.parametrize(
    ("row", "code"),
    [
        (june_row(BillingPeriodStart="2026-05-01T00:00:00Z"), "wrong_period"),
        (june_row(BilledCost="twelve"), "unreadable_amount"),
        (june_row(ChargePeriodStart=""), "unreadable_date"),
        (june_row(ChargeCategory="Refund"), "unknown_charge_category"),
        (june_row(ServiceName=""), "missing_value"),
    ],
)
def test_bad_rows_block_the_load(gold, tmp_path, row, code):
    export = write_focus(tmp_path / "june.csv", [row])
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "0.33")])
    before = digest(gold)
    report = load_month(
        gold, provider="AWS", period="2026-06", exports=[export], invoices=invoices,
        as_of=AFTER_JUNE_CLOSE,
    )  # fmt: skip
    assert code in codes(report) and not report.published
    assert digest(gold) == before


def test_missing_columns_and_an_open_month_are_refused(gold, tmp_path):
    bare = tmp_path / "bare.csv"
    bare.write_text("BillingAccountId,BilledCost\npayer-1,1\n", encoding="utf-8")
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "1")])
    report = load_month(gold, provider="AWS", period="2026-06", exports=[bare],
                        invoices=invoices, as_of=AFTER_JUNE_CLOSE)  # fmt: skip
    assert "missing_columns" in codes(report)

    export = write_focus(tmp_path / "june.csv", [june_row(BilledCost="1", EffectiveCost="1")])
    report = load_month(gold, provider="AWS", period="2026-06", exports=[export],
                        invoices=invoices, as_of=date(2026, 7, 10))  # fmt: skip
    assert codes(report) == {"period_not_closed"}


def test_dry_run_checks_everything_and_changes_nothing(gold, tmp_path):
    export = write_focus(tmp_path / "june.csv", [june_row(BilledCost="1", EffectiveCost="1")])
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "1")])
    before = digest(gold)
    report = load_month(gold, provider="AWS", period="2026-06", exports=[export],
                        invoices=invoices, as_of=AFTER_JUNE_CLOSE, dry_run=True)  # fmt: skip
    assert report.errors == [] and not report.published
    assert digest(gold) == before


def test_tag_keys_come_from_settings(gold, tmp_path):
    export = write_focus(tmp_path / "june.csv", [
        june_row(BilledCost="1", EffectiveCost="1", Tags=json.dumps({"CostProject": "PRJ-0102"}))
    ])  # fmt: skip
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "1")])
    report = load_month(
        gold, provider="AWS", period="2026-06", exports=[export], invoices=invoices,
        as_of=AFTER_JUNE_CLOSE, settings=IngestionSettings(project_tag="CostProject"),
    )  # fmt: skip
    assert report.tag_coverage_pct == Decimal("100.00")


# ------------------------------------------------------------------ around it


def test_a_file_with_real_billing_data_is_never_rebuilt(gold, tmp_path):
    export = write_focus(tmp_path / "june.csv", [june_row(BilledCost="1", EffectiveCost="1")])
    invoices = write_invoices(tmp_path / "inv.csv", [("AWS", "payer-1", "2026-06", "USD", "1")])
    load_month(gold, provider="AWS", period="2026-06", exports=[export], invoices=invoices,
               as_of=AFTER_JUNE_CLOSE)  # fmt: skip
    before = digest(gold)
    assert ensure_gold(gold) == gold
    assert digest(gold) == before


def test_cli_exit_codes(gold, tmp_path, capsys):
    export = write_focus(tmp_path / "june.csv", [june_row(BilledCost="1", EffectiveCost="1")])
    good = write_invoices(tmp_path / "good.csv", [("AWS", "payer-1", "2026-06", "USD", "1")])
    bad = write_invoices(tmp_path / "bad.csv", [("AWS", "payer-1", "2026-06", "USD", "2")])
    common = ["load", "--gold", str(gold), "--provider", "aws", "--period", "2026-06",
              "--export", str(export), "--as-of", "2026-07-22"]  # fmt: skip
    assert cli([*common, "--invoices", str(bad)]) == 1
    report_path = tmp_path / "report.json"
    assert cli([*common, "--invoices", str(good), "--report", str(report_path)]) == 0
    assert json.loads(report_path.read_text())["published"] is True
    assert cli([*common, "--invoices", str(tmp_path / "missing.csv")]) == 2


def test_a_failed_load_queues_a_notification(gold, tmp_path, monkeypatch):
    from finops_agent.persistence.store import Store, create_store_engine

    store_url = str(tmp_path / "finops.db")
    store = Store(create_store_engine(store_url))
    monkeypatch.setenv("FINOPS_STORE_URL", store_url)
    export = write_focus(tmp_path / "june.csv", [june_row(BilledCost="1", EffectiveCost="1")])
    bad = write_invoices(tmp_path / "bad.csv", [("AWS", "payer-1", "2026-06", "USD", "2")])
    args = ["load", "--gold", str(gold), "--provider", "AWS", "--period", "2026-06",
            "--export", str(export), "--invoices", str(bad), "--as-of", "2026-07-22"]  # fmt: skip
    assert cli(args) == 1
    assert cli(args) == 1  # the same files again: one notification, not two
    (pending,) = store.pending_notifications(max_attempts=5)
    assert pending["kind"] == "ingestion_failed"
    assert "reconciliation_mismatch" in pending["body"]
