"""The query service as an MCP server.

Agents see seven tools. None of them takes a user, a department or a date as an
argument: the caller is resolved from the access token in the request metadata,
and "today" comes from the server's clock.

No ``from __future__ import annotations`` here: FastMCP inspects the real
annotation objects to find the ``Context`` parameter.
"""

import logging
from collections.abc import Callable
from datetime import date
from typing import Annotated

import anyio
from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field, ValidationError

from finops_agent.clock import Clock, system_clock
from finops_agent.contracts.principal import Principal
from finops_agent.contracts.query import CompareSpec, QueryResult, QuerySpec
from finops_agent.identity.directory import CallerAuthenticator, NotAuthorized
from finops_agent.identity.tokens import InvalidToken
from finops_agent.query_service.periods import business_today
from finops_agent.query_service.service import QueryService
from finops_agent.tools.context import AUTHORIZATION_META, meta_value

SERVER_NAME = "finops-query"

Period = Annotated[str, Field(description="Billing month as YYYY-MM")]
Filters = Annotated[
    dict[str, list[str]] | None,
    Field(description="Dimension name to allowed values, e.g. {'project_id': ['PRJ-0101']}"),
]


def _invalid(error: ValidationError) -> QueryResult:
    # Field names and reasons only. Input values are left out of the message.
    problems = "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or 'request'}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    )
    return QueryResult(status="invalid_request", error_code="invalid_request", message=problems)


def build_query_server(
    service: QueryService,
    authenticator: CallerAuthenticator,
    clock: Clock = system_clock,
) -> FastMCP:
    logging.getLogger("mcp.server").setLevel(logging.WARNING)
    server = FastMCP(SERVER_NAME)

    async def run(
        context: Context, action: Callable[[Principal, date], QueryResult]
    ) -> QueryResult:
        try:
            principal = authenticator.principal(meta_value(context, AUTHORIZATION_META))
        except InvalidToken as exc:
            return QueryResult(status="denied", error_code="unauthenticated", message=str(exc))
        except NotAuthorized as exc:
            return QueryResult(status="denied", error_code="not_authorized", message=str(exc))
        as_of = business_today(clock())
        # DuckDB and Athena calls block, so they run off the event loop. That
        # keeps independent tool calls running side by side.
        return await anyio.to_thread.run_sync(action, principal, as_of)

    @server.tool()
    async def resolve_project(
        text: Annotated[str, Field(description="Project code, name or alias as the user wrote it")],
        ctx: Context,
    ) -> QueryResult:
        """Find the project a user means. Call this before any cost query that names a project.

        Returns status "ok" with exactly one candidate only for a unique exact
        match. "needs_clarification" lists up to five candidates for the user to
        choose from; never pick one of them yourself.
        """
        return await run(
            ctx, lambda principal, as_of: service.resolve_project(principal, text, as_of)
        )

    @server.tool()
    async def data_availability(ctx: Context) -> QueryResult:
        """List the latest closed billing month for each source (AWS, AZURE, ONPREM)."""
        return await run(ctx, service.data_availability)

    @server.tool()
    async def query_cost(
        metric: Annotated[
            str,
            Field(
                description=(
                    "billed_cost (invoice basis), effective_cost (amortized basis), "
                    "list_cost (on-demand price) or usage_quantity"
                )
            ),
        ],
        period_start: Period,
        period_end: Period,
        ctx: Context,
        group_by: Annotated[
            list[str] | None, Field(description="Up to three dimensions to break the total down by")
        ] = None,
        filters: Filters = None,
        top_n: Annotated[int | None, Field(description="Keep only the largest N groups")] = None,
    ) -> QueryResult:
        """Total one cost metric over closed billing months, optionally grouped.

        Use for "how much did X cost in <period>". The total always covers every
        matching row, even when the grouped list is cut to top_n. If the month is
        not closed the status is "period_not_closed"; do not ask for another
        month instead unless the user agrees.
        """
        try:
            spec = QuerySpec(
                metric=metric,
                period_start=period_start,
                period_end=period_end,
                group_by=tuple(group_by or ()),
                filters={key: tuple(values) for key, values in (filters or {}).items()},
                top_n=top_n,
            )
        except ValidationError as error:
            return _invalid(error)
        return await run(ctx, lambda principal, as_of: service.query_cost(principal, spec, as_of))

    @server.tool()
    async def compare_periods(
        metric: Annotated[str, Field(description="billed_cost, effective_cost or list_cost")],
        period_prev: Period,
        period_curr: Period,
        ctx: Context,
        filters: Filters = None,
        breakdown_by: Annotated[
            str | None, Field(description="One dimension to list the largest changes by")
        ] = None,
        top_n: Annotated[int, Field(description="How many changes to list")] = 10,
    ) -> QueryResult:
        """Explain a month-over-month cost change.

        Returns the change split into usage, rate (price and discount), credits
        and adjustments, and other charges. Read the split before explaining a
        change: credits and adjustments are one-off and are not a usage change.
        """
        try:
            spec = CompareSpec(
                metric=metric,
                period_prev=period_prev,
                period_curr=period_curr,
                filters={key: tuple(values) for key, values in (filters or {}).items()},
                breakdown_by=breakdown_by,
                top_n=top_n,
            )
        except ValidationError as error:
            return _invalid(error)
        return await run(
            ctx, lambda principal, as_of: service.compare_periods(principal, spec, as_of)
        )

    ProjectId = Annotated[str, Field(description="Project code as resolved, e.g. PRJ-0104")]

    @server.tool()
    async def optimization_candidates(project_id: ProjectId, ctx: Context) -> QueryResult:
        """Open vendor recommendations (AWS Cost Optimization Hub, Azure Advisor) for a project.

        Each row has the resource's environment and criticality. The vendor's
        estimate is a starting point: whether a recommendation can be done and
        what it would really save is checked afterwards, not by the vendor.
        """
        return await run(
            ctx,
            lambda principal, as_of: service.optimization_candidates(principal, project_id, as_of),
        )

    @server.tool()
    async def project_context(project_id: ProjectId, ctx: Context) -> QueryResult:
        """A project's start and end dates, status and latest closed month's budget position."""
        return await run(
            ctx, lambda principal, as_of: service.project_context(principal, project_id, as_of)
        )

    @server.tool()
    async def commitment_coverage(project_id: ProjectId, ctx: Context) -> QueryResult:
        """Savings Plans and reservations that cover the project's accounts, with coverage."""
        return await run(
            ctx,
            lambda principal, as_of: service.commitment_coverage(principal, project_id, as_of),
        )

    @server.tool()
    async def explain_allocation(
        project_id: ProjectId,
        period: Annotated[str, Field(description="One closed billing month, YYYY-MM")],
        ctx: Context,
    ) -> QueryResult:
        """How much of the shared cost pool is allocated to a project in a month, and why.

        Follows the shared cost allocation standard (POL-FIN-007): the pool (shared
        platform projects and cost without a project) is allocated per currency in
        proportion to direct amortized cost. Returns the project's direct cost, the
        pool and its items, the allocation share, the allocated amount and the fully
        loaded cost. Only group totals are shown, never another project's figures.
        """
        return await run(
            ctx,
            lambda principal, as_of: service.explain_allocation(
                principal, project_id, period, as_of
            ),
        )

    return server


def main() -> None:
    """Run the query service as its own process, speaking MCP over stdio.

    The process gets no user identity from its parent. It verifies the token on
    each call with the identity provider's public key and looks up the caller's
    scope itself.
    """
    import os
    from pathlib import Path

    from cryptography.hazmat.primitives import serialization

    from finops_agent.clock import fixed_clock
    from finops_agent.identity.directory import PermissionDirectory
    from finops_agent.identity.tokens import DEFAULT_AUDIENCE, DEFAULT_ISSUER, JwtVerifier
    from finops_agent.persistence.store import Store, create_store_engine
    from finops_agent.query_service.executor import DuckDBExecutor

    public_key = serialization.load_pem_public_key(
        Path(os.environ["FINOPS_JWT_PUBLIC_KEY_PATH"]).read_bytes()
    )
    verifier = JwtVerifier(
        {os.environ["FINOPS_JWT_KEY_ID"]: public_key},
        issuer=os.environ.get("FINOPS_JWT_ISSUER", DEFAULT_ISSUER),
        audience=os.environ.get("FINOPS_JWT_AUDIENCE", DEFAULT_AUDIENCE),
    )
    store = Store(create_store_engine(os.environ["FINOPS_STORE_URL"]))
    authenticator = CallerAuthenticator(verifier, PermissionDirectory(store))
    as_of = os.environ.get("FINOPS_AS_OF")
    clock = fixed_clock(as_of) if as_of else system_clock
    service = QueryService(DuckDBExecutor(os.environ["FINOPS_GOLD_PATH"]))
    build_query_server(service, authenticator, clock).run("stdio")


if __name__ == "__main__":
    main()
