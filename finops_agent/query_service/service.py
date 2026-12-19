"""The query service: the only way an agent reads cost data.

An agent sends a ``QuerySpec`` or ``CompareSpec``. This service validates it
against the semantic catalog, adds the caller's data scope, checks the month is
closed, builds and runs the SQL, and returns numbers as citable facts.

Everything that must be the same on every run lives here as code: periods,
cost basis handling, the month-over-month split and the row filter.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from finops_agent.contracts.money import round_cents, to_decimal
from finops_agent.contracts.principal import DataScope, Principal
from finops_agent.contracts.query import (
    BasisComparison,
    ChangeDecomposition,
    CompareSpec,
    Fact,
    Provenance,
    QueryResult,
    QuerySpec,
)
from finops_agent.query_service.builder import BuiltQuery, QueryRejected, SqlBuilder
from finops_agent.query_service.catalog import Catalog, default_catalog
from finops_agent.query_service.executor import (
    ExecutionResult,
    Executor,
    QueryFailed,
    QueryTimeout,
)
from finops_agent.query_service.guard import UnsafeSql, assert_safe_select
from finops_agent.query_service.periods import close_date, publish_deadline

# Invoice and amortized cost are reported together above this relative gap.
BASIS_DIVERGENCE_THRESHOLD = Decimal("0.10")
# Credits and adjustments at or above this share of a change must be called out.
ONE_OFF_SHARE_THRESHOLD = Decimal("0.30")
MAX_PROJECT_CANDIDATES = 5

# Reference tables the service reads itself; agents cannot query them directly.
PUBLICATIONS_RELATION = "gold_publications"
PROJECT_RELATION = "dim_project"
RECOMMENDATION_RELATION = "vendor_recommendation"
RESOURCE_RELATION = "dim_resource"
BUDGET_RELATION = "ref_budget"
COVERAGE_RELATION = "ref_commitment_coverage"
_ALL_DATA = DataScope(all_data=True)
# The shared cost pool of POL-FIN-007: shared platform projects and unattributed cost.
SHARED_PROJECT_PREFIX = "PRJ-SHARED-"
UNATTRIBUTED_PROJECT = "UNKNOWN"


class _Call:
    """Collects the queries and facts of one tool call."""

    def __init__(self, service: QueryService, principal: Principal, as_of: date) -> None:
        self.service = service
        self.principal = principal
        self.as_of = as_of
        self.call_id = uuid.uuid4().hex[:8]
        self.query_ids: list[str] = []
        self.sql: list[str] = []
        self.datasets: list[str] = []
        self.facts: list[Fact] = []
        self.data_through: dict[str, str] = {}

    def run(self, query: BuiltQuery) -> ExecutionResult:
        assert_safe_select(
            query.sql, schema=self.service.schema, allowed_relations=self.service.relations
        )
        result = self.service.executor.execute(
            query.sql, query.params, timeout_seconds=self.service.catalog.limits.timeout_seconds
        )
        self.query_ids.append(result.query_id)
        self.sql.append(query.sql)
        if query.dataset not in self.datasets:
            self.datasets.append(query.dataset)
        return result

    def fact(
        self,
        name: str,
        value: Any,
        unit: str,
        *,
        query_id: str,
        metric: str | None = None,
        period: str | None = None,
        dimensions: dict[str, str] | None = None,
    ) -> Fact:
        fact = Fact(
            fact_id=f"fact-{self.call_id}-{len(self.facts) + 1:02d}",
            name=name,
            value=to_decimal(value),
            unit=unit,
            metric=metric,
            period=period,
            dimensions=dimensions or {},
            query_id=query_id,
        )
        self.facts.append(fact)
        return fact

    def provenance(self) -> Provenance:
        scope = self.principal.scope
        if scope.all_data:
            scope_text = "all data"
        else:
            scope_text = (
                f"departments={list(scope.department_codes)}; projects={list(scope.project_ids)}"
            )
        return Provenance(
            query_ids=tuple(self.query_ids),
            engine=self.service.executor.engine,
            dataset=", ".join(self.datasets),
            catalog_version=self.service.catalog.version,
            as_of=self.as_of.isoformat(),
            data_through=self.data_through,
            scope_applied=scope_text,
            sql=tuple(self.sql),
        )

    def result(self, status: str, **fields: Any) -> QueryResult:
        return QueryResult(status=status, facts=self.facts, provenance=self.provenance(), **fields)

    def failure(self, status: str, error_code: str, message: str) -> QueryResult:
        # A failed call returns no numbers, so nothing partial can be quoted.
        self.facts = []
        return self.result(status, error_code=error_code, message=message)


def _period_label(start: str, end: str) -> str:
    return start if start == end else f"{start}..{end}"


def _text(value: Any) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


class QueryService:
    def __init__(
        self, executor: Executor, catalog: Catalog | None = None, schema: str = "gold"
    ) -> None:
        self.executor = executor
        self.catalog = catalog or default_catalog()
        self.schema = schema
        self.builder = SqlBuilder(self.catalog, schema)
        self.relations = self.catalog.relations | {
            PUBLICATIONS_RELATION,
            PROJECT_RELATION,
            RECOMMENDATION_RELATION,
            RESOURCE_RELATION,
            BUDGET_RELATION,
            COVERAGE_RELATION,
        }

    # ------------------------------------------------------------- entry points

    def data_availability(self, principal: Principal, as_of: date) -> QueryResult:
        """The latest closed billing month per source, as of a date."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._data_availability(call))

    def query_cost(self, principal: Principal, spec: QuerySpec, as_of: date) -> QueryResult:
        """One metric over closed billing months, optionally grouped."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._query_cost(call, spec))

    def compare_periods(self, principal: Principal, spec: CompareSpec, as_of: date) -> QueryResult:
        """A month-over-month change, split into usage, rate and one-off parts."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._compare_periods(call, spec))

    def resolve_project(self, principal: Principal, text: str, as_of: date) -> QueryResult:
        """Map a project name or code the user typed to one project the caller may see."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._resolve_project(call, text))

    def _guarded(self, call: _Call, action: Any) -> QueryResult:
        try:
            return action()
        except QueryRejected as exc:
            return call.failure(exc.code, exc.code, exc.message)
        except QueryTimeout as exc:
            return call.failure("error", "timeout", str(exc))
        except UnsafeSql as exc:
            return call.failure("error", "unsafe_sql", str(exc))
        except QueryFailed:
            return call.failure("error", "engine_error", "The query engine failed")

    # ---------------------------------------------------------------- periods

    def _latest_closed(self, call: _Call) -> dict[str, str]:
        relation = f"{self.schema}.{PUBLICATIONS_RELATION}"
        query = BuiltQuery(
            f"SELECT provider, MAX(billing_period) AS latest_period FROM {relation} "
            f"WHERE published_date <= CAST(? AS DATE) GROUP BY provider ORDER BY provider",
            (call.as_of.isoformat(),),
            PUBLICATIONS_RELATION,
        )
        latest = {row["provider"]: row["latest_period"] for row in call.run(query).rows}
        call.data_through = latest
        return latest

    def _data_availability(self, call: _Call) -> QueryResult:
        if call.principal.scope.is_empty:
            raise QueryRejected("denied", "The caller has no data scope")
        latest = self._latest_closed(call)
        rows = [
            {"provider": provider, "latest_closed_period": period}
            for provider, period in latest.items()
        ]
        return call.result("ok" if rows else "no_data", rows=rows)

    def _providers(self, call: _Call, filters: dict[str, tuple[str, ...]]) -> list[str] | None:
        """Sources behind a selection; ``None`` means the caller may not see it."""
        scope = call.principal.scope
        visible = call.run(self.builder.providers_in_selection(filters, scope)).rows
        if visible or scope.all_data:
            return [row["provider"] for row in visible]
        exists = call.run(self.builder.providers_in_selection(filters, _ALL_DATA)).rows
        return None if exists else []

    def _unclosed(
        self, call: _Call, providers: list[str], periods: tuple[str, ...]
    ) -> QueryResult | None:
        """A ``period_not_closed`` result if any requested month is still open.

        The requested month is never swapped for an earlier one. The caller is
        told what is closed and decides what to ask for next.
        """
        latest = self._latest_closed(call)
        requested = max(periods)
        open_rows = []
        for provider in providers:
            closed_through = latest.get(provider)
            if closed_through is None or requested > closed_through:
                open_rows.append(
                    {
                        "provider": provider,
                        "requested_period": requested,
                        "latest_closed_period": closed_through,
                        "close_date": close_date(provider, requested).isoformat(),
                        "available_by": publish_deadline(provider, requested).isoformat(),
                    }
                )
        if not open_rows:
            return None
        parts = [
            f"{row['provider']} closes {row['close_date']} (latest closed month: "
            f"{row['latest_closed_period'] or 'none'})"
            for row in open_rows
        ]
        closed = sorted(set(providers) - {row["provider"] for row in open_rows})
        message = f"Billing month {requested} is not closed yet: " + "; ".join(parts) + "."
        if closed:
            message += f" It is closed for {', '.join(closed)}."
        return call.result(
            "period_not_closed", error_code="period_not_closed", message=message, rows=open_rows
        )

    def _selection_check(
        self, call: _Call, filters: dict[str, tuple[str, ...]], periods: tuple[str, ...]
    ) -> QueryResult | None:
        providers = self._providers(call, filters)
        if providers is None:
            raise QueryRejected("denied", "This selection is outside the caller's data scope")
        if not providers:
            return call.result(
                "no_data", message="No cost records match these filters in any month."
            )
        return self._unclosed(call, providers, periods)

    # ------------------------------------------------------------------- cost

    def _query_cost(self, call: _Call, spec: QuerySpec) -> QueryResult:
        scope = call.principal.scope
        aggregate = self.builder.aggregate(spec, scope)  # validates before any query runs
        metric = self.catalog.metrics[spec.metric]
        early = self._selection_check(call, spec.filters, (spec.period_end,))
        if early is not None:
            return early

        period = _period_label(spec.period_start, spec.period_end)
        totals = call.run(self.builder.totals(spec, scope))
        if not totals.rows:
            return call.result(
                "no_data",
                message=(
                    f"No cost records for {period} match these filters. "
                    "That is missing data, not a cost of zero."
                ),
            )
        notes: list[str] = []
        if len(totals.rows) > 1:
            currencies = ", ".join(row["currency"] for row in totals.rows)
            notes.append(
                f"Amounts are in {currencies}. They are not added together, and rows in "
                "different currencies cannot be compared by size."
            )

        is_money = metric.kind == "money"
        if is_money:
            for row in totals.rows:
                call.fact(
                    f"total {spec.metric}",
                    row[spec.metric],
                    row["currency"],
                    query_id=totals.query_id,
                    metric=spec.metric,
                    period=period,
                )

        rows: list[dict[str, Any]] = []
        truncated = False
        if spec.group_by:
            grouped = call.run(aggregate)
            limit = aggregate.row_limit or self.catalog.limits.max_rows
            rows = grouped.rows[:limit]
            truncated = len(grouped.rows) > limit
            for row in rows:
                dimensions = {name: _text(row[self._column(name)]) for name in spec.group_by}
                label = ", ".join(f"{key}={value}" for key, value in dimensions.items())
                call.fact(
                    f"{spec.metric} for {label}",
                    row["value"],
                    row["currency"] if is_money else "units",
                    query_id=grouped.query_id,
                    metric=spec.metric,
                    period=period,
                    dimensions=dimensions,
                )
            if truncated:
                notes.append(f"Only the top {limit} rows are listed; the total covers every row.")

        comparisons: list[BasisComparison] = []
        if spec.metric in ("billed_cost", "effective_cost"):
            comparisons = self._basis_comparisons(call, spec, totals, period)
            if comparisons:
                notes.append(
                    "Invoice cost and amortized cost differ by more than 10% here; "
                    "both are returned and the answer must state which one it uses."
                )
        if is_money:
            notes += self._later_adjustments(call, spec, period)
        return call.result(
            "ok",
            cost_basis=spec.metric if is_money else None,
            rows=[{key: _plain(value) for key, value in row.items()} for row in rows],
            truncated=truncated,
            basis_comparison=comparisons,
            notes=notes,
        )

    def _later_adjustments(self, call: _Call, spec: QuerySpec, period: str) -> list[str]:
        """Facts and notes for credits or adjustments of this month billed later.

        The month's total is not changed: a closed month reads as it was closed.
        """
        query = self.builder.later_adjustments(spec, call.principal.scope)
        if query is None:
            return []
        notes = []
        result = call.run(query)
        for row in result.rows:
            booked_in = str(row["booked_in"])
            call.fact(
                f"later {row['charge_category']} for {period}",
                row["value"],
                row["currency"],
                query_id=result.query_id,
                metric=spec.metric,
                period=period,
                dimensions={
                    "charge_category": row["charge_category"],
                    "service": row["service"],
                    "booked_in": booked_in,
                },
            )
            notes.append(
                f"A {row['charge_category']} of {row['currency']} {row['value']:,.2f} for "
                f"{period} was billed in {booked_in}. {period} is reported as it was closed; "
                f"the {row['charge_category']} counts in {booked_in}. Say so in the answer."
            )
        return notes

    def _column(self, dimension: str) -> str:
        return self.catalog.dimensions[dimension].column

    def _basis_comparisons(
        self, call: _Call, spec: QuerySpec, totals: ExecutionResult, period: str
    ) -> list[BasisComparison]:
        diverging = {}
        for row in totals.rows:
            billed = to_decimal(row["billed_cost"])
            effective = to_decimal(row["effective_cost"])
            larger = max(abs(billed), abs(effective))
            if larger == 0:
                continue
            gap = abs(billed - effective) / larger
            if gap > BASIS_DIVERGENCE_THRESHOLD:
                diverging[row["currency"]] = (billed, effective, gap)
        if not diverging:
            return []

        drivers = call.run(self.builder.basis_drivers(spec, call.principal.scope))
        other = "effective_cost" if spec.metric == "billed_cost" else "billed_cost"
        comparisons = []
        for currency, (billed, effective, gap) in diverging.items():
            # The requested basis is already a fact; add the other so both can be cited.
            call.fact(
                f"total {other}",
                effective if other == "effective_cost" else billed,
                currency,
                query_id=totals.query_id,
                metric=other,
                period=period,
            )
            call.fact(
                "basis difference",
                billed - effective,
                currency,
                query_id=totals.query_id,
                period=period,
            )
            driver_rows = [
                row
                for row in drivers.rows
                if row["currency"] == currency and row["billed_cost"] != row["effective_cost"]
            ]
            for row in driver_rows:
                call.fact(
                    f"basis driver {row['charge_category']}",
                    row["billed_cost"] - row["effective_cost"],
                    currency,
                    query_id=drivers.query_id,
                    period=period,
                    dimensions={"charge_category": row["charge_category"]},
                )
            # The gap as a share of the larger basis is a figure answers use ("invoice
            # cost is 28.21% higher"); without its own fact a real model cited the
            # money fact for it and the answer failed the cited-figure check.
            call.fact(
                "basis difference pct",
                round_cents(gap * 100),
                "percent",
                query_id=totals.query_id,
                period=period,
            )
            comparisons.append(
                BasisComparison(
                    currency=currency,
                    billed_cost=billed,
                    effective_cost=effective,
                    difference=billed - effective,
                    difference_pct=round_cents(gap * 100),
                    drivers=tuple(
                        {
                            "charge_category": row["charge_category"],
                            "billed_cost": str(row["billed_cost"]),
                            "effective_cost": str(row["effective_cost"]),
                            "difference": str(row["billed_cost"] - row["effective_cost"]),
                        }
                        for row in driver_rows
                    ),
                )
            )
        return comparisons

    # ---------------------------------------------------------------- compare

    def _compare_periods(self, call: _Call, spec: CompareSpec) -> QueryResult:
        scope = call.principal.scope
        decomposition_query = self.builder.decomposition(spec, scope)
        breakdown_query = self.builder.change_breakdown(spec, scope) if spec.breakdown_by else None
        early = self._selection_check(call, spec.filters, (spec.period_prev, spec.period_curr))
        if early is not None:
            return early

        result = call.run(decomposition_query)
        if not result.rows:
            return call.result(
                "no_data",
                message=(
                    f"No cost records in {spec.period_prev} or {spec.period_curr} "
                    "match these filters."
                ),
            )
        notes: list[str] = []
        if len(result.rows) > 1:
            notes.append("Each currency is compared on its own; amounts are not added together.")

        decompositions = []
        for row in result.rows:
            decomposition = self._decompose(row)
            decompositions.append(decomposition)
            currency = decomposition.currency
            for name, value, month in (
                ("total_prev", decomposition.total_prev, spec.period_prev),
                ("total_curr", decomposition.total_curr, spec.period_curr),
                ("total_change", decomposition.total_change, None),
                ("usage_change", decomposition.usage_change, None),
                ("rate_change", decomposition.rate_change, None),
                ("credit_adjustment_change", decomposition.credit_adjustment_change, None),
                ("other_change", decomposition.other_change, None),
            ):
                call.fact(
                    name,
                    value,
                    currency,
                    query_id=result.query_id,
                    metric=spec.metric,
                    period=month or f"{spec.period_prev}..{spec.period_curr}",
                )
            if decomposition.total_prev != 0:
                call.fact(
                    "total_change_pct",
                    round_cents(decomposition.total_change / abs(decomposition.total_prev) * 100),
                    "percent",
                    query_id=result.query_id,
                    metric=spec.metric,
                    period=f"{spec.period_prev}..{spec.period_curr}",
                )
            if decomposition.one_off_dominant:
                notes.append(
                    f"{currency}: credits and adjustments make up "
                    f"{round_cents(decomposition.credit_adjustment_share * 100)}% of the change. "
                    "They are one-off items and must not be described as a usage change."
                )

        one_off_items: list[dict[str, Any]] = []
        if any(item.one_off_dominant for item in decompositions):
            one_off_items = self._one_off_items(call, spec)

        rows: list[dict[str, Any]] = []
        truncated = False
        if breakdown_query is not None:
            breakdown = call.run(breakdown_query)
            truncated = len(breakdown.rows) > spec.top_n
            column = self._column(spec.breakdown_by)
            for row in breakdown.rows[: spec.top_n]:
                rows.append({key: _plain(value) for key, value in row.items()})
                call.fact(
                    f"change for {spec.breakdown_by}={_text(row[column])}",
                    row["change"],
                    row["currency"],
                    query_id=breakdown.query_id,
                    metric=spec.metric,
                    period=f"{spec.period_prev}..{spec.period_curr}",
                    dimensions={spec.breakdown_by: _text(row[column])},
                )
        return call.result(
            "ok",
            cost_basis=spec.metric,
            decomposition=decompositions,
            one_off_items=one_off_items,
            rows=rows,
            truncated=truncated,
            notes=notes,
        )

    @staticmethod
    def _decompose(row: dict[str, Any]) -> ChangeDecomposition:
        total_prev = to_decimal(row["total_prev"])
        total_curr = to_decimal(row["total_curr"])
        usage_rows_change = to_decimal(row["usage_rows_change"])
        credit_change = to_decimal(row["credit_adjustment_change"])
        other_change = to_decimal(row["other_change"])
        # The usage effect is a quantity times a rate, so it is rounded once here.
        # The rate effect is the exact remainder, so the four parts always add up.
        usage_change = round_cents(to_decimal(row["usage_effect"]))
        rate_change = usage_rows_change - usage_change
        total_change = total_curr - total_prev
        if total_change != 0:
            share = abs(credit_change) / abs(total_change)
        else:
            share = Decimal(1) if credit_change != 0 else Decimal(0)
        return ChangeDecomposition(
            currency=row["currency"],
            total_prev=total_prev,
            total_curr=total_curr,
            total_change=total_change,
            usage_change=usage_change,
            rate_change=rate_change,
            credit_adjustment_change=credit_change,
            other_change=other_change,
            credit_adjustment_share=share.quantize(Decimal("0.0001")),
            one_off_dominant=share >= ONE_OFF_SHARE_THRESHOLD,
        )

    def _one_off_items(self, call: _Call, spec: CompareSpec) -> list[dict[str, Any]]:
        query = self.builder.one_off_items(spec, call.principal.scope)
        if query is None:
            return []
        result = call.run(query)
        items = []
        for row in result.rows:
            original = row["original_billing_period"] or spec.period_curr
            call.fact(
                f"{row['charge_category']} on {row['service']} (original billing month {original})",
                row["value"],
                row["currency"],
                query_id=result.query_id,
                metric=spec.metric,
                period=spec.period_curr,
                dimensions={"charge_category": row["charge_category"], "service": row["service"]},
            )
            items.append(
                {
                    "charge_category": row["charge_category"],
                    "service": row["service"],
                    "booked_in": spec.period_curr,
                    "original_billing_period": original,
                    "currency": row["currency"],
                    "value": str(row["value"]),
                }
            )
        return items

    # --------------------------------------------------------------- projects

    def _resolve_project(self, call: _Call, text: str) -> QueryResult:
        wanted = " ".join(text.lower().split())
        if not wanted:
            raise QueryRejected("invalid_request", "Project text is empty")
        predicate, params = self.builder.scope_predicate(
            call.principal.scope,
            department_column="owning_department_code",
            project_column="project_id",
        )
        where = "project_id <> 'UNKNOWN'" + (f" AND {predicate}" if predicate else "")
        query = BuiltQuery(
            f"SELECT project_id, project_name, aliases, owning_department_code, "
            f"institution_name, lifecycle_status FROM {self.schema}.{PROJECT_RELATION} "
            f"WHERE {where} ORDER BY project_id LIMIT 5000",
            tuple(params),
            PROJECT_RELATION,
        )
        projects = call.run(query).rows

        def names(row: dict[str, Any]) -> list[str]:
            aliases = [alias for alias in (row["aliases"] or "").split("|") if alias]
            return [value.lower() for value in (row["project_id"], row["project_name"], *aliases)]

        def candidate(row: dict[str, Any]) -> dict[str, Any]:
            return {
                "project_id": row["project_id"],
                "project_name": row["project_name"],
                "department_code": row["owning_department_code"],
                "institution_name": row["institution_name"],
                "lifecycle_status": row["lifecycle_status"],
            }

        exact = [row for row in projects if wanted in names(row)]
        if len(exact) == 1:
            return call.result("ok", candidates=[candidate(exact[0])])
        # "Patient Portal Analytics (PRJ-0105)": a real model passed the name and the
        # code together, which matched neither. One accessible code in the text, with
        # nothing else or that project's own name around it, is that project. A code
        # whose name disagrees still goes to the user.
        if not exact:
            coded = [
                row
                for row in projects
                if re.search(rf"\b{re.escape(row['project_id'].lower())}\b", wanted)
            ]
            if len(coded) == 1:
                rest = re.sub(rf"\b{re.escape(coded[0]['project_id'].lower())}\b", " ", wanted)
                rest = " ".join(re.sub(r"[()\[\],:;-]", " ", rest).split())
                if not rest or rest in names(coded[0]):
                    return call.result("ok", candidates=[candidate(coded[0])])
        # Without exactly one exact match the user chooses; the service never guesses.
        partial = exact or [row for row in projects if any(wanted in name for name in names(row))]
        if not partial:
            return call.result("no_data", message=f"No project you can access matches {text!r}.")
        shown = partial[:MAX_PROJECT_CANDIDATES]
        message = f"{len(partial)} projects match {text!r}. Which one do you mean?"
        if len(partial) > len(shown):
            message += f" Showing the first {len(shown)}; a project code narrows it down."
        return call.result(
            "needs_clarification",
            error_code="ambiguous_project",
            message=message,
            candidates=[candidate(row) for row in shown],
        )

    # ----------------------------------------------------------- optimization

    def optimization_candidates(
        self, principal: Principal, project_id: str, as_of: date
    ) -> QueryResult:
        """Open vendor recommendations for one project, with each resource's environment."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._optimization_candidates(call, project_id))

    def project_context(self, principal: Principal, project_id: str, as_of: date) -> QueryResult:
        """Lifecycle dates and the latest closed month's budget position of one project."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._project_context(call, project_id))

    def commitment_coverage(
        self, principal: Principal, project_id: str, as_of: date
    ) -> QueryResult:
        """Commitments that can cover the project's accounts, in the latest closed month."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._commitment_coverage(call, project_id))

    def explain_allocation(
        self, principal: Principal, project_id: str, period: str, as_of: date
    ) -> QueryResult:
        """The project's share of the shared cost pool in one closed month (POL-FIN-007)."""
        call = _Call(self, principal, as_of)
        return self._guarded(call, lambda: self._explain_allocation(call, project_id, period))

    def _explain_allocation(self, call: _Call, project_id: str, period: str) -> QueryResult:
        """POL-FIN-007 section 3, computed: each closed month the shared pool (shared
        platform projects and cost without a project) is allocated per currency in
        proportion to each project's direct amortized cost.

        Only group totals are returned, never another project's figures.
        """
        self._project_in_scope(call, project_id)
        if project_id.startswith(SHARED_PROJECT_PREFIX):
            raise QueryRejected("invalid_request", f"{project_id} is part of the shared pool.")
        providers = self._providers(call, {"project_id": (project_id,)}) or []
        unclosed = self._unclosed(call, providers, (period,)) if providers else None
        if unclosed is not None:
            return unclosed
        relation = f"{self.schema}.agg_daily_cost"
        pool = "(project_id LIKE ? OR project_id = ? OR project_id IS NULL)"
        totals = call.run(
            BuiltQuery(
                f"SELECT currency, "
                f"SUM(CASE WHEN project_id = ? THEN effective_cost ELSE 0 END) AS direct, "
                f"SUM(CASE WHEN {pool} THEN effective_cost ELSE 0 END) AS pool, "
                f"SUM(CASE WHEN NOT {pool} THEN effective_cost ELSE 0 END) AS all_direct "
                f"FROM {relation} WHERE billing_period = ? GROUP BY currency ORDER BY currency",
                (project_id, f"{SHARED_PROJECT_PREFIX}%", UNATTRIBUTED_PROJECT,
                 f"{SHARED_PROJECT_PREFIX}%", UNATTRIBUTED_PROJECT, period),
                "agg_daily_cost",
            )
        )  # fmt: skip
        items = call.run(
            BuiltQuery(
                f"SELECT currency, COALESCE(project_id, ?) AS source, service, "
                f"SUM(effective_cost) AS amount FROM {relation} "
                f"WHERE billing_period = ? AND {pool} GROUP BY ALL ORDER BY amount DESC",
                (UNATTRIBUTED_PROJECT, period, f"{SHARED_PROJECT_PREFIX}%",
                 UNATTRIBUTED_PROJECT),
                "agg_daily_cost",
            )
        )  # fmt: skip
        rows: list[dict[str, Any]] = []
        for row in totals.rows:
            direct = to_decimal(row["direct"])
            if direct == 0:
                continue
            currency = row["currency"]
            pool_total, all_direct = to_decimal(row["pool"]), to_decimal(row["all_direct"])
            share = (direct / all_direct) if all_direct else Decimal("0")
            allocated = (pool_total * share).quantize(Decimal("0.01"), ROUND_HALF_UP)
            qid = totals.query_id
            common = {"metric": "effective_cost", "period": period, "query_id": qid}
            call.fact("direct cost", direct, currency, **common)
            call.fact("shared pool", pool_total, currency, **common)
            call.fact("all projects' direct cost", all_direct, currency, **common)
            call.fact("allocation share", (share * 100).quantize(Decimal("0.01"), ROUND_HALF_UP),
                      "percent", query_id=qid, period=period)  # fmt: skip
            call.fact("allocated shared cost", allocated, currency, **common)
            call.fact("fully loaded cost", direct + allocated, currency, **common)
            for item in items.rows:
                if item["currency"] != currency:
                    continue
                kind = "untagged" if item["source"] == UNATTRIBUTED_PROJECT else item["source"]
                call.fact(f"shared pool item: {kind}, {item['service']}",
                          item["amount"], currency, metric="effective_cost", period=period,
                          query_id=items.query_id,
                          dimensions={"source": kind, "service": item["service"]})  # fmt: skip
            rows.append({"currency": currency, "project_id": project_id, "period": period})
        if not rows:
            return call.result("no_data", message=f"{project_id} has no direct cost in {period}.")
        return call.result(
            "ok",
            rows=rows,
            notes=[
                "Allocated per POL-FIN-007 section 3: the shared pool is allocated every closed "
                "month, per currency, in proportion to each project's direct cost on the "
                "amortized basis. Project figures are quoted without allocated shared cost "
                "unless the fully loaded cost is asked for."
            ],
        )

    def _project_in_scope(self, call: _Call, project_id: str) -> dict[str, Any]:
        """The project row, if the caller may see it. Raises otherwise."""
        if call.principal.scope.is_empty:
            raise QueryRejected("denied", "The caller has no data scope")
        query = BuiltQuery(
            f"SELECT project_id, project_name, owning_department_code, start_date, end_date, "
            f"lifecycle_status FROM {self.schema}.{PROJECT_RELATION} WHERE project_id = ?",
            (project_id,),
            PROJECT_RELATION,
        )
        rows = call.run(query).rows
        if not rows:
            raise QueryRejected("no_data", f"Project {project_id} does not exist.")
        row = rows[0]
        if not call.principal.scope.allows_project(project_id, row["owning_department_code"]):
            raise QueryRejected("denied", f"Project {project_id} is outside your data scope.")
        return row

    def _optimization_candidates(self, call: _Call, project_id: str) -> QueryResult:
        self._project_in_scope(call, project_id)
        query = BuiltQuery(
            f"SELECT r.recommendation_id, r.source, r.provider, r.account_id, r.resource_id, "
            f"r.recommendation_type, r.recommended_action, r.current_configuration, "
            f"r.recommended_configuration, r.utilization_p95_pct, r.estimated_monthly_savings, "
            f"r.currency, r.commitment_term_months, r.generated_date, d.service, "
            f"d.environment, d.criticality "
            f"FROM {self.schema}.{RECOMMENDATION_RELATION} r "
            f"LEFT JOIN {self.schema}.{RESOURCE_RELATION} d "
            f"ON d.resource_id = r.resource_id AND d.is_current "
            f"WHERE r.project_id = ? AND r.status = 'open' "
            f"ORDER BY r.estimated_monthly_savings DESC, r.recommendation_id LIMIT 50",
            (project_id,),
            RECOMMENDATION_RELATION,
        )
        result = call.run(query)
        rows = [{key: _plain(value) for key, value in row.items()} for row in result.rows]
        for row in rows:
            dimensions = {"recommendation_id": row["recommendation_id"]}
            call.fact(
                "vendor estimated monthly savings",
                row["estimated_monthly_savings"],
                row["currency"],
                query_id=result.query_id,
                dimensions=dimensions,
            )
            if row["utilization_p95_pct"] is not None:
                call.fact(
                    "p95 utilization",
                    row["utilization_p95_pct"],
                    "percent",
                    query_id=result.query_id,
                    dimensions=dimensions,
                )
        if not rows:
            return call.result("no_data", message=f"No open recommendation for {project_id}.")
        return call.result(
            "ok",
            rows=rows,
            notes=[
                "Vendor estimates are before any check: environment, criticality, project "
                "end date, budget and existing commitment coverage still apply."
            ],
        )

    def _project_context(self, call: _Call, project_id: str) -> QueryResult:
        project = self._project_in_scope(call, project_id)
        latest = self._latest_closed(call)
        period = max(latest.values()) if latest else None
        rows: list[dict[str, Any]] = [
            {
                "kind": "project",
                "project_id": project["project_id"],
                "project_name": project["project_name"],
                "department_code": project["owning_department_code"],
                "start_date": _plain(project["start_date"]),
                "end_date": _plain(project["end_date"]),
                "lifecycle_status": project["lifecycle_status"],
                "as_of": call.as_of.isoformat(),
            }
        ]
        if period is None:
            return call.result("ok", rows=rows, notes=["No closed month is published yet."])
        # Budgets are on the amortized basis per policy, so actuals are too.
        query = BuiltQuery(
            f"SELECT b.currency, b.budget_amount, "
            f"COALESCE((SELECT SUM(a.effective_cost) FROM {self.schema}.agg_daily_cost a "
            f"WHERE a.project_id = b.project_id AND a.billing_period = b.billing_period "
            f"AND a.currency = b.currency), 0) AS actual "
            f"FROM {self.schema}.{BUDGET_RELATION} b "
            f"WHERE b.project_id = ? AND b.billing_period = ? ORDER BY b.currency",
            (project_id, period),
            BUDGET_RELATION,
        )
        result = call.run(query)
        for row in result.rows:
            budget, actual = to_decimal(row["budget_amount"]), to_decimal(row["actual"])
            used = round_cents(actual / budget * 100) if budget else None
            dimensions = {"project_id": project_id}
            call.fact("monthly budget", budget, row["currency"], query_id=result.query_id,
                      metric="effective_cost", period=period, dimensions=dimensions)  # fmt: skip
            call.fact("amortized cost against budget", actual, row["currency"],
                      query_id=result.query_id, metric="effective_cost", period=period,
                      dimensions=dimensions)  # fmt: skip
            if used is not None:
                call.fact("budget used", used, "percent", query_id=result.query_id,
                          period=period, dimensions=dimensions)  # fmt: skip
            rows.append(
                {
                    "kind": "budget",
                    "billing_period": period,
                    "currency": row["currency"],
                    "budget_amount": str(budget),
                    "actual_effective_cost": str(actual),
                    "budget_used_pct": str(used) if used is not None else None,
                    "over_budget": bool(budget and actual > budget),
                }
            )
        return call.result("ok", rows=rows)

    def _commitment_coverage(self, call: _Call, project_id: str) -> QueryResult:
        self._project_in_scope(call, project_id)
        latest = self._latest_closed(call)
        if not latest:
            return call.result("no_data", message="No closed month is published yet.")
        accounts = BuiltQuery(
            f"SELECT DISTINCT provider, account_id, currency FROM {self.schema}.agg_daily_cost "
            f"WHERE project_id = ? AND billing_period IN ({', '.join('?' for _ in latest)}) "
            f"ORDER BY provider, account_id",
            (project_id, *latest.values()),
            "daily_aggregate",
        )
        used = [row for row in call.run(accounts).rows if latest.get(row["provider"])]
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for account in used:
            period = latest[account["provider"]]
            # Organisation-wide commitments ("payer", "enrollment") cover every account
            # of their provider; others cover only their own account.
            query = BuiltQuery(
                f"SELECT commitment_id, commitment_type, scope_account_id, term_start, term_end, "
                f"utilization_pct, coverage_pct, currency FROM {self.schema}.{COVERAGE_RELATION} "
                f"WHERE billing_period = ? AND provider = ? AND currency = ? "
                f"AND scope_account_id IN (?, 'payer', 'enrollment') ORDER BY commitment_id",
                (period, account["provider"], account["currency"], account["account_id"]),
                COVERAGE_RELATION,
            )
            result = call.run(query)
            for row in result.rows:
                key = f"{row['commitment_id']}|{account['account_id']}"
                if key in seen:
                    continue
                seen.add(key)
                dimensions = {
                    "commitment_id": row["commitment_id"],
                    "account_id": account["account_id"],
                }
                call.fact("commitment coverage", row["coverage_pct"], "percent",
                          query_id=result.query_id, period=period,
                          dimensions=dimensions)  # fmt: skip
                rows.append(
                    {
                        "provider": account["provider"],
                        "account_id": account["account_id"],
                        "billing_period": period,
                        **{key: _plain(value) for key, value in row.items()},
                    }
                )
        if not rows:
            return call.result("no_data", message=f"No commitment covers {project_id}'s accounts.")
        return call.result("ok", rows=rows)


def _plain(value: Any) -> Any:
    """Row values as JSON-safe types; amounts stay exact as strings."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return value
