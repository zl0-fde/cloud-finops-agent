from decimal import Decimal

import duckdb
import pytest

from finops_agent.synthetic.gold import GoldConfig, build_gold
from finops_agent.synthetic.scenarios import COST_BASIS, CREDIT, UNCLOSED_MONTH


@pytest.fixture(scope="module")
def gold(gold_path):
    connection = duckdb.connect(str(gold_path), read_only=True)
    yield connection
    connection.close()


def test_credit_scenario_is_planted_to_the_cent(gold):
    rows = gold.execute(
        "SELECT billing_period, charge_category, SUM(effective_cost) "
        "FROM gold.vw_finops_cost WHERE project_id = ? GROUP BY 1, 2 ORDER BY 1, 2",
        [CREDIT.project_id],
    ).fetchall()
    by_key = {(period, category): amount for period, category, amount in rows}
    assert by_key[(CREDIT.period_prev, "usage")] == CREDIT.usage_cost
    assert by_key[(CREDIT.period_curr, "usage")] == CREDIT.usage_cost
    assert by_key[(CREDIT.period_curr, "credit")] == CREDIT.credit


def test_cost_basis_scenario_is_planted_to_the_cent(gold):
    billed, effective = gold.execute(
        "SELECT SUM(billed_cost), SUM(effective_cost) FROM gold.vw_finops_cost "
        "WHERE project_id = ? AND billing_period = ?",
        [COST_BASIS.project_id, COST_BASIS.period],
    ).fetchone()
    assert (billed, effective) == (COST_BASIS.billed_total, COST_BASIS.effective_total)


def test_publications_follow_the_close_calendar(gold):
    latest = dict(
        gold.execute(
            "SELECT provider, MAX(billing_period) FROM gold.gold_publications "
            "WHERE published_date <= CAST(? AS DATE) GROUP BY 1",
            [UNCLOSED_MONTH.as_of],
        ).fetchall()
    )
    assert latest["AWS"] == latest["AZURE"] == UNCLOSED_MONTH.latest_closed_cloud
    assert latest["ONPREM"] == UNCLOSED_MONTH.latest_closed_onprem


def test_aggregate_matches_the_serving_view(gold):
    view, aggregate = gold.execute(
        "SELECT (SELECT SUM(effective_cost) FROM gold.vw_finops_cost), "
        "(SELECT SUM(effective_cost) FROM gold.agg_daily_cost)"
    ).fetchone()
    assert view == aggregate
    assert view > Decimal(0)
    assert gold.execute("SELECT DISTINCT currency FROM gold.agg_daily_cost").fetchall() == [
        ("SGD",)
    ]


def test_sgd_amounts_reconcile_to_the_bills(gold):
    """Conversion conserves the source amounts and applies the month's rate row by row."""
    # Source currency totals in the view equal the fact table (which matches the invoices).
    source = dict(
        gold.execute(
            "SELECT currency, SUM(billed_cost) FROM gold.fact_finops_cost GROUP BY 1"
        ).fetchall()
    )
    served = dict(
        gold.execute(
            "SELECT source_currency, SUM(source_billed_cost) FROM gold.vw_finops_cost GROUP BY 1"
        ).fetchall()
    )
    assert served == source and set(source) == {"SGD", "USD"}
    # Every row: SGD = source x rate, rounded to the cent; SGD rows are unchanged.
    wrong = gold.execute(
        "SELECT COUNT(*) FROM gold.vw_finops_cost "
        "WHERE fx_rate IS NULL OR currency <> 'SGD' "
        "OR billed_cost <> ROUND(source_billed_cost * fx_rate, 2) "
        "OR effective_cost <> ROUND(source_effective_cost * fx_rate, 2) "
        "OR (source_currency = 'SGD' AND (fx_rate <> 1 OR billed_cost <> source_billed_cost))"
    ).fetchone()[0]
    assert wrong == 0
    # The rate used is the published month-end rate for that bill's month.
    rates = gold.execute(
        "SELECT COUNT(DISTINCT v.fx_rate) FROM gold.vw_finops_cost v JOIN gold.ref_fx_rate x "
        "ON x.billing_period = v.billing_period AND x.from_currency = v.source_currency "
        "WHERE x.rate <> v.fx_rate"
    ).fetchone()[0]
    assert rates == 0


def test_reference_tables_the_agent_reads_are_in_sgd(gold):
    for table in ("vendor_recommendation", "ref_commitment_coverage", "ref_budget"):
        assert gold.execute(f"SELECT DISTINCT currency FROM gold.{table}").fetchall() == [
            ("SGD",)
        ], table
    usd = gold.execute(
        "SELECT source_estimated_monthly_savings, fx_rate, estimated_monthly_savings "
        "FROM gold.vendor_recommendation WHERE source_currency = 'USD'"
    ).fetchall()
    assert usd
    for amount, rate, converted in usd:
        assert converted == (amount * rate).quantize(Decimal("0.01"))


def test_same_seed_gives_the_same_data(tmp_path, gold):
    again = build_gold(tmp_path / "again.duckdb", GoldConfig.small())
    connection = duckdb.connect(str(again.path), read_only=True)
    query = "SELECT COUNT(*), SUM(billed_cost), SUM(usage_quantity) FROM gold.fact_finops_cost"
    assert connection.execute(query).fetchone() == gold.execute(query).fetchone()
    connection.close()
