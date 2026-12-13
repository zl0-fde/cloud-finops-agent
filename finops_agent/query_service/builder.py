"""Builds SQL from a validated request and the semantic catalog.

Identifiers (tables, columns) come only from the catalog. Values are never
formatted into the SQL text: each becomes a ``?`` placeholder and travels as a
bound parameter, which is how Athena ``ExecutionParameters`` work too.
"""

from __future__ import annotations

from dataclasses import dataclass

from finops_agent.contracts.principal import DataScope
from finops_agent.contracts.query import CompareSpec, QuerySpec
from finops_agent.query_service.catalog import Catalog, Dataset
from finops_agent.query_service.periods import next_period, period_range

ONE_OFF_CATEGORIES = ("credit", "adjustment")
MAX_FILTER_VALUES = 50


class QueryRejected(Exception):
    """The request cannot be built. ``code`` maps to a tool status."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class BuiltQuery:
    sql: str
    params: tuple[str, ...]
    dataset: str
    row_limit: int | None = None


class SqlBuilder:
    def __init__(self, catalog: Catalog, schema: str = "gold") -> None:
        self.catalog = catalog
        self.schema = schema

    # ----------------------------------------------------------------- validation

    def _column(self, dimension: str) -> str:
        try:
            return self.catalog.dimensions[dimension].column
        except KeyError:
            raise QueryRejected("invalid_request", f"Unknown dimension: {dimension}") from None

    def _metric_column(self, metric: str) -> str:
        try:
            return self.catalog.metrics[metric].column
        except KeyError:
            raise QueryRejected("invalid_request", f"Unknown metric: {metric}") from None

    def _check_filters(self, filters: dict[str, tuple[str, ...]]) -> None:
        for dimension, values in filters.items():
            definition = self.catalog.dimensions.get(dimension)
            if definition is None:
                raise QueryRejected("invalid_request", f"Unknown filter dimension: {dimension}")
            if not values:
                raise QueryRejected("invalid_request", f"Filter on {dimension} has no values")
            if len(values) > MAX_FILTER_VALUES:
                raise QueryRejected("invalid_request", f"Too many values for {dimension}")
            if definition.values:
                unknown = sorted(set(values) - set(definition.values))
                if unknown:
                    raise QueryRejected(
                        "invalid_request",
                        f"{dimension} must be one of {list(definition.values)}, got {unknown}",
                    )

    def _dataset(self, dimensions: set[str], months: int, filters: dict) -> Dataset:
        dataset = self.catalog.dataset_for(dimensions)
        if dataset is None:
            raise QueryRejected("unsupported", f"No dataset provides all of: {sorted(dimensions)}")
        if dataset.max_months is not None and months > dataset.max_months:
            raise QueryRejected(
                "unsupported",
                f"{dataset.name} queries cover at most {dataset.max_months} months",
            )
        if dataset.requires_filter_on_any and not (
            set(dataset.requires_filter_on_any) & set(filters)
        ):
            raise QueryRejected(
                "unsupported",
                f"{dataset.name} queries need a filter on one of "
                f"{list(dataset.requires_filter_on_any)}",
            )
        return dataset

    def validate(self, spec: QuerySpec) -> Dataset:
        metric = self.catalog.metrics.get(spec.metric)
        if metric is None:
            raise QueryRejected("invalid_request", f"Unknown metric: {spec.metric}")
        if len(set(spec.group_by)) != len(spec.group_by):
            raise QueryRejected("invalid_request", "group_by has duplicates")
        if len(spec.group_by) > self.catalog.limits.max_group_by:
            raise QueryRejected(
                "invalid_request",
                f"At most {self.catalog.limits.max_group_by} group_by dimensions",
            )
        for dimension in spec.group_by:
            self._column(dimension)
        missing = [name for name in metric.requires_group_by if name not in spec.group_by]
        if missing:
            raise QueryRejected("invalid_request", f"{spec.metric} must be grouped by {missing}")
        self._check_filters(spec.filters)
        months = len(period_range(spec.period_start, spec.period_end))
        if months > self.catalog.limits.max_months:
            raise QueryRejected(
                "unsupported", f"At most {self.catalog.limits.max_months} months per query"
            )
        return self._dataset(set(spec.group_by) | set(spec.filters), months, spec.filters)

    # ------------------------------------------------------------------- clauses

    def _relation(self, dataset: Dataset) -> str:
        return f"{self.schema}.{dataset.relation}"

    def _filter_clauses(
        self, filters: dict[str, tuple[str, ...]], scope: DataScope
    ) -> tuple[list[str], list[str]]:
        clauses: list[str] = []
        params: list[str] = []
        for dimension in sorted(filters):
            values = filters[dimension]
            placeholders = ", ".join("?" for _ in values)
            clauses.append(f"{self._column(dimension)} IN ({placeholders})")
            params.extend(values)
        scope_clause, scope_params = self.scope_predicate(scope)
        if scope_clause:
            clauses.append(scope_clause)
            params.extend(scope_params)
        return clauses, params

    def scope_predicate(
        self,
        scope: DataScope,
        department_column: str | None = None,
        project_column: str | None = None,
    ) -> tuple[str, list[str]]:
        """The row filter for the caller's data scope.

        The scope comes from the verified identity. It is added to every query
        here, in the service, and is never taken from a model-supplied argument.
        """
        if scope.is_empty:
            raise QueryRejected("denied", "The caller has no data scope")
        if scope.all_data:
            return "", []
        department_column = department_column or self.catalog.scope.department_column
        project_column = project_column or self.catalog.scope.project_column
        parts: list[str] = []
        params: list[str] = []
        if scope.department_codes:
            placeholders = ", ".join("?" for _ in scope.department_codes)
            parts.append(f"{department_column} IN ({placeholders})")
            params.extend(scope.department_codes)
        if scope.project_ids:
            placeholders = ", ".join("?" for _ in scope.project_ids)
            parts.append(f"{project_column} IN ({placeholders})")
            params.extend(scope.project_ids)
        return "(" + " OR ".join(parts) + ")", params

    # ------------------------------------------------------------------- queries

    def aggregate(self, spec: QuerySpec, scope: DataScope) -> BuiltQuery:
        """One metric over a period, grouped by the requested dimensions."""
        dataset = self.validate(spec)
        metric = self.catalog.metrics[spec.metric]
        period = self.catalog.period_column
        group_columns = [self._column(dimension) for dimension in spec.group_by]
        if metric.kind == "money":
            group_columns.append(self.catalog.currency_column)
        clauses, params = self._filter_clauses(spec.filters, scope)
        where = [f"{period} >= ?", f"{period} < ?", *clauses]
        row_limit = spec.top_n or self.catalog.limits.max_rows
        select = ", ".join([*group_columns, f"SUM({metric.column}) AS value"])
        sql = f"SELECT {select} FROM {self._relation(dataset)} WHERE {' AND '.join(where)}"
        if group_columns:
            sql += f" GROUP BY {', '.join(group_columns)}"
            sql += f" ORDER BY value DESC, {', '.join(group_columns)}"
        # One extra row tells the caller whether the result was cut off.
        sql += f" LIMIT {int(row_limit) + 1}"
        return BuiltQuery(
            sql, (spec.period_start, next_period(spec.period_end), *params), dataset.name, row_limit
        )

    def totals(self, spec: QuerySpec, scope: DataScope) -> BuiltQuery:
        """All three cost bases for the whole selection, per currency.

        Computed in SQL over every matching row, so the total is right even
        when the grouped result is limited to the top N.
        """
        dataset = self.validate(spec)
        period = self.catalog.period_column
        currency = self.catalog.currency_column
        clauses, params = self._filter_clauses(spec.filters, scope)
        where = [f"{period} >= ?", f"{period} < ?", *clauses]
        sql = (
            f"SELECT {currency}, SUM(billed_cost) AS billed_cost, "
            f"SUM(effective_cost) AS effective_cost, SUM(list_cost) AS list_cost, "
            f"COUNT(*) AS row_count FROM {self._relation(dataset)} "
            f"WHERE {' AND '.join(where)} GROUP BY {currency} ORDER BY {currency}"
        )
        return BuiltQuery(
            sql, (spec.period_start, next_period(spec.period_end), *params), dataset.name
        )

    def basis_drivers(self, spec: QuerySpec, scope: DataScope) -> BuiltQuery:
        """Where invoice cost and amortized cost differ, by charge category."""
        dataset = self.validate(spec)
        period = self.catalog.period_column
        currency = self.catalog.currency_column
        clauses, params = self._filter_clauses(spec.filters, scope)
        where = [f"{period} >= ?", f"{period} < ?", *clauses]
        sql = (
            f"SELECT {currency}, charge_category, SUM(billed_cost) AS billed_cost, "
            f"SUM(effective_cost) AS effective_cost FROM {self._relation(dataset)} "
            f"WHERE {' AND '.join(where)} GROUP BY {currency}, charge_category "
            f"ORDER BY {currency}, charge_category"
        )
        return BuiltQuery(
            sql, (spec.period_start, next_period(spec.period_end), *params), dataset.name
        )

    def providers_in_selection(
        self, filters: dict[str, tuple[str, ...]], scope: DataScope
    ) -> BuiltQuery:
        """Which sources (AWS, Azure, on-prem) the selection draws on."""
        self._check_filters(filters)
        dataset = self._dataset(set(filters) | {"provider"}, 1, filters)
        clauses, params = self._filter_clauses(filters, scope)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT DISTINCT provider FROM {self._relation(dataset)}{where} ORDER BY provider"
        return BuiltQuery(sql, tuple(params), dataset.name)

    def _compare_dataset(self, compare: CompareSpec, extra: set[str]) -> Dataset:
        self._metric_column(compare.metric)
        self._check_filters(compare.filters)
        return self._dataset(set(compare.filters) | extra, 2, compare.filters)

    def decomposition(self, compare: CompareSpec, scope: DataScope) -> BuiltQuery:
        """Split a month-over-month change into usage, rate and one-off parts.

        Per account, project and service: the usage effect is the change in
        quantity priced at last month's rate. What is left of the usage-row
        change is the rate effect (price and discount). Credits and adjustments
        are separate rows in the bill, so they are summed on their own.
        """
        dataset = self._compare_dataset(compare, {"account_id", "project_id", "service"})
        metric = self._metric_column(compare.metric)
        period = self.catalog.period_column
        currency = self.catalog.currency_column
        one_off = ", ".join(f"'{category}'" for category in ONE_OFF_CATEGORIES)

        def month_sum(column: str, condition: str, alias: str) -> list[str]:
            return [
                f"SUM(CASE WHEN {period} = ? AND {condition} THEN {column} ELSE 0 END) "
                f"AS {alias}_{suffix}"
                for suffix in ("prev", "curr")
            ]

        selected = [
            *month_sum(metric, "charge_category = 'usage'", "c"),
            *month_sum("usage_quantity", "charge_category = 'usage'", "q"),
            *month_sum(metric, f"charge_category IN ({one_off})", "x"),
            *month_sum(metric, f"charge_category NOT IN ('usage', {one_off})", "o"),
        ]
        clauses, params = self._filter_clauses(compare.filters, scope)
        where = [f"{period} IN (?, ?)", *clauses]
        months = (compare.period_prev, compare.period_curr)
        sql = (
            f"WITH base AS (SELECT account_id, project_id, service, {currency}, "
            f"{', '.join(selected)} FROM {self._relation(dataset)} "
            f"WHERE {' AND '.join(where)} "
            f"GROUP BY account_id, project_id, service, {currency}) "
            f"SELECT {currency}, "
            f"SUM(c_prev + x_prev + o_prev) AS total_prev, "
            f"SUM(c_curr + x_curr + o_curr) AS total_curr, "
            f"SUM(c_curr - c_prev) AS usage_rows_change, "
            f"SUM(CASE WHEN q_prev > 0 "
            f"THEN CAST(q_curr - q_prev AS DOUBLE) * CAST(c_prev AS DOUBLE) "
            f"/ CAST(q_prev AS DOUBLE) ELSE CAST(c_curr - c_prev AS DOUBLE) END) AS usage_effect, "
            f"SUM(x_curr - x_prev) AS credit_adjustment_change, "
            f"SUM(o_curr - o_prev) AS other_change "
            f"FROM base GROUP BY {currency} ORDER BY {currency}"
        )
        return BuiltQuery(sql, (*months * 4, *months, *params), dataset.name)

    def change_breakdown(self, compare: CompareSpec, scope: DataScope) -> BuiltQuery:
        """The largest changes between two months along one dimension."""
        if compare.breakdown_by is None:
            raise QueryRejected("invalid_request", "breakdown_by is required")
        column = self._column(compare.breakdown_by)
        dataset = self._compare_dataset(compare, {compare.breakdown_by})
        metric = self._metric_column(compare.metric)
        period = self.catalog.period_column
        currency = self.catalog.currency_column
        clauses, params = self._filter_clauses(compare.filters, scope)
        where = [f"{period} IN (?, ?)", *clauses]
        sql = (
            f"SELECT t.{column}, t.{currency}, t.value_prev, t.value_curr, "
            f"t.value_curr - t.value_prev AS change FROM ("
            f"SELECT {column}, {currency}, "
            f"SUM(CASE WHEN {period} = ? THEN {metric} ELSE 0 END) AS value_prev, "
            f"SUM(CASE WHEN {period} = ? THEN {metric} ELSE 0 END) AS value_curr "
            f"FROM {self._relation(dataset)} WHERE {' AND '.join(where)} "
            f"GROUP BY {column}, {currency}) t "
            f"ORDER BY ABS(t.value_curr - t.value_prev) DESC, t.{column} "
            f"LIMIT {int(compare.top_n) + 1}"
        )
        months = (compare.period_prev, compare.period_curr)
        return BuiltQuery(sql, (*months, *months, *params), dataset.name, compare.top_n)

    def one_off_items(self, compare: CompareSpec, scope: DataScope) -> BuiltQuery | None:
        """Credit and adjustment lines of the current month, with their original month.

        Needs the detail view, which is only allowed with a project or account
        filter; returns ``None`` when the selection is too broad for that.
        """
        dimensions = set(compare.filters) | {"resource_id"}
        try:
            dataset = self._dataset(dimensions, 1, compare.filters)
        except QueryRejected:
            return None
        metric = self._metric_column(compare.metric)
        period = self.catalog.period_column
        currency = self.catalog.currency_column
        one_off = ", ".join(f"'{category}'" for category in ONE_OFF_CATEGORIES)
        clauses, params = self._filter_clauses(compare.filters, scope)
        where = [f"{period} = ?", f"charge_category IN ({one_off})", *clauses]
        sql = (
            f"SELECT charge_category, service, original_billing_period, {currency}, "
            f"SUM({metric}) AS value FROM {self._relation(dataset)} "
            f"WHERE {' AND '.join(where)} "
            f"GROUP BY charge_category, service, original_billing_period, {currency} "
            f"ORDER BY value, service LIMIT 20"
        )
        return BuiltQuery(sql, (compare.period_curr, *params), dataset.name)

    def later_adjustments(self, spec: QuerySpec, scope: DataScope) -> BuiltQuery | None:
        """Credits and adjustments for this one month that were billed in a later month.

        A closed month is reported as it was closed; these lines count in the month
        they were billed. Listing them lets an answer say so instead of silently
        disagreeing with a later invoice. Same detail-view rule as ``one_off_items``.
        """
        if spec.period_start != spec.period_end:
            return None
        dimensions = set(spec.filters) | {"resource_id"}
        try:
            dataset = self._dataset(dimensions, 1, spec.filters)
        except QueryRejected:
            return None
        metric = self._metric_column(spec.metric)
        period = self.catalog.period_column
        currency = self.catalog.currency_column
        one_off = ", ".join(f"'{category}'" for category in ONE_OFF_CATEGORIES)
        clauses, params = self._filter_clauses(spec.filters, scope)
        where = [
            "original_billing_period = ?",
            f"{period} > ?",
            f"charge_category IN ({one_off})",
            *clauses,
        ]
        sql = (
            f"SELECT charge_category, service, {period} AS booked_in, {currency}, "
            f"SUM({metric}) AS value FROM {self._relation(dataset)} "
            f"WHERE {' AND '.join(where)} "
            f"GROUP BY charge_category, service, {period}, {currency} "
            f"ORDER BY {period}, service LIMIT 20"
        )
        return BuiltQuery(sql, (spec.period_start, spec.period_start, *params), dataset.name)
