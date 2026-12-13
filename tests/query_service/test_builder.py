import pytest

from finops_agent.contracts import CompareSpec, DataScope, QuerySpec
from finops_agent.query_service.builder import QueryRejected, SqlBuilder
from finops_agent.query_service.catalog import default_catalog
from finops_agent.query_service.guard import UnsafeSql, assert_safe_select, transpiles_to

ALL = DataScope(all_data=True)
DEPT = DataScope(department_codes=("RGH-CLIN",), project_ids=("PRJ-0102",))


@pytest.fixture(scope="module")
def builder() -> SqlBuilder:
    return SqlBuilder(default_catalog())


def spec(**overrides) -> QuerySpec:
    base = {"metric": "effective_cost", "period_start": "2026-01", "period_end": "2026-03"}
    return QuerySpec(**(base | overrides))


def compare(**overrides) -> CompareSpec:
    base = {"metric": "effective_cost", "period_prev": "2026-04", "period_curr": "2026-05"}
    return CompareSpec(**(base | overrides))


def test_values_travel_as_parameters_never_as_sql_text(builder):
    hostile = "PRJ-0101' OR '1'='1"
    built = builder.aggregate(spec(filters={"project_id": (hostile,)}), ALL)
    assert hostile not in built.sql
    assert "'" not in built.sql
    assert built.params == ("2026-01", "2026-04", hostile)


def test_period_is_half_open_and_money_is_grouped_by_currency(builder):
    built = builder.aggregate(spec(group_by=("service",), top_n=5), ALL)
    assert "billing_period >= ? AND billing_period < ?" in built.sql
    assert "GROUP BY service, currency" in built.sql
    assert built.sql.endswith("LIMIT 6")  # one extra row reveals truncation
    assert built.row_limit == 5


def test_scope_is_added_from_the_principal(builder):
    built = builder.aggregate(spec(), DEPT)
    assert "(department_code IN (?) OR project_id IN (?))" in built.sql
    assert built.params[-2:] == ("RGH-CLIN", "PRJ-0102")
    assert "department_code IN" not in builder.aggregate(spec(), ALL).sql


def test_empty_scope_is_denied(builder):
    with pytest.raises(QueryRejected) as error:
        builder.aggregate(spec(), DataScope())
    assert error.value.code == "denied"


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"metric": "profit"}, "invalid_request"),
        ({"group_by": ("owner",)}, "invalid_request"),
        ({"group_by": ("service", "service")}, "invalid_request"),
        ({"group_by": ("service", "provider", "project_id", "environment")}, "invalid_request"),
        ({"filters": {"billing_period; DROP TABLE x": ("1",)}}, "invalid_request"),
        ({"filters": {"environment": ("production",)}}, "invalid_request"),
        ({"filters": {"service": ()}}, "invalid_request"),
        ({"metric": "usage_quantity"}, "invalid_request"),
        ({"period_start": "2023-01", "period_end": "2026-03"}, "unsupported"),
        # Resource detail needs a project or account filter and a short range.
        ({"group_by": ("resource_id",)}, "unsupported"),
        (
            {
                "group_by": ("resource_id",),
                "filters": {"project_id": ("PRJ-0101",)},
                "period_start": "2025-10",
            },
            "unsupported",
        ),
    ],
)
def test_requests_outside_the_catalog_are_rejected(builder, overrides, code):
    with pytest.raises(QueryRejected) as error:
        builder.aggregate(spec(**overrides), ALL)
    assert error.value.code == code


def test_cheapest_dataset_that_has_the_dimensions_is_chosen(builder):
    assert builder.aggregate(spec(group_by=("service",)), ALL).dataset == "daily_aggregate"
    detail = builder.aggregate(
        spec(group_by=("resource_id",), filters={"project_id": ("PRJ-0101",)}), ALL
    )
    assert detail.dataset == "cost_detail"
    assert "gold.vw_finops_cost" in detail.sql


def test_every_generated_query_passes_the_guard_and_reads_as_athena_sql(builder):
    relations = default_catalog().relations
    filters = {"project_id": ("PRJ-0101",)}
    queries = [
        builder.aggregate(spec(group_by=("service", "provider"), filters=filters), DEPT),
        builder.totals(spec(filters=filters), DEPT),
        builder.basis_drivers(spec(filters=filters), DEPT),
        builder.providers_in_selection(filters, DEPT),
        builder.decomposition(compare(filters=filters), DEPT),
        builder.change_breakdown(compare(filters=filters, breakdown_by="service"), DEPT),
        builder.one_off_items(compare(filters=filters), DEPT),
    ]
    for query in queries:
        assert query.sql.count("?") == len(query.params)
        assert_safe_select(query.sql, schema="gold", allowed_relations=relations)
        assert transpiles_to(query.sql, "athena")


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE gold.agg_daily_cost",
        "SELECT 1 FROM gold.agg_daily_cost; SELECT 2 FROM gold.agg_daily_cost",
        "SELECT * FROM gold.dim_account",
        "SELECT * FROM other.agg_daily_cost",
        "SELECT * FROM agg_daily_cost",
        "SELECT * FROM read_csv('C:/secrets.csv')",
        "INSERT INTO gold.agg_daily_cost SELECT * FROM gold.agg_daily_cost",
        "SELECT * FROM gold.agg_daily_cost WHERE x IN (SELECT y FROM gold.ref_budget)",
        "COPY gold.agg_daily_cost TO 'out.csv'",
        "not sql at all (",
    ],
)
def test_guard_rejects_anything_but_one_select_on_allowed_tables(sql):
    with pytest.raises(UnsafeSql):
        assert_safe_select(sql, schema="gold", allowed_relations=default_catalog().relations)
