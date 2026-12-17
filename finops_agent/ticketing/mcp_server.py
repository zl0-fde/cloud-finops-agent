"""The ticketing system as an MCP server: one write tool and its status lookup.

The reporter is the verified caller, read from the access token; it is not an
argument. The server checks that the caller may see the project the ticket is
about, even though only code (never a model) calls this tool.

No ``from __future__ import annotations`` here: FastMCP inspects the real
annotation objects to find the ``Context`` parameter.
"""

import logging
from typing import Annotated

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from finops_agent.contracts.proposal import TicketResult
from finops_agent.identity.directory import CallerAuthenticator, NotAuthorized
from finops_agent.identity.tokens import InvalidToken
from finops_agent.ticketing.jira import TicketingUnavailable
from finops_agent.ticketing.tracker import TicketTracker
from finops_agent.tools.context import AUTHORIZATION_META, meta_value

SERVER_NAME = "finops-ticketing"


def build_ticketing_server(tracker: TicketTracker, authenticator: CallerAuthenticator) -> FastMCP:
    logging.getLogger("mcp.server").setLevel(logging.WARNING)
    server = FastMCP(SERVER_NAME)

    @server.tool()
    async def create_ticket(
        proposal_id: Annotated[str, Field(min_length=5, max_length=64)],
        project_id: Annotated[str, Field(min_length=3, max_length=64)],
        department_code: Annotated[str, Field(min_length=3, max_length=32)],
        summary: Annotated[str, Field(min_length=5, max_length=255)],
        assignee: Annotated[str, Field(min_length=3, max_length=255)],
        description: dict,
        ctx: Context,
    ) -> TicketResult:
        """Raise a ticket in the operations project for an approved proposal.

        One proposal has at most one ticket: calling again with the same
        proposal_id returns the existing ticket with duplicate=true.
        """
        try:
            principal = authenticator.principal(meta_value(ctx, AUTHORIZATION_META))
        except InvalidToken as exc:
            return TicketResult(status="denied", error_code="unauthenticated", message=str(exc))
        except NotAuthorized as exc:
            return TicketResult(status="denied", error_code="not_authorized", message=str(exc))
        if not principal.scope.allows_project(project_id, department_code):
            return TicketResult(
                status="denied",
                error_code="not_authorized",
                message=f"Project {project_id} is outside your data scope.",
            )
        # Fault injection exists only on the built-in fake tracker; a tracker that
        # fronts a real ticketing system (create_or_get / by_proposal / all) has none.
        fault = getattr(tracker, "next_fault", lambda: None)()
        if fault == "throttled":
            return TicketResult(status="error", error_code="throttled", message="Rate limited")
        if fault == "timeout_before_commit":
            return TicketResult(status="error", error_code="timeout", message="No reply in time")
        try:
            ticket, created = tracker.create_or_get(
                proposal_id=proposal_id,
                project_id=project_id,
                summary=summary,
                description=description,
                assignee=assignee,
                reporter=principal.user_id,
            )
        except TicketingUnavailable as exc:
            return TicketResult(status="error", error_code=exc.code, message=str(exc))
        if fault == "timeout_after_commit":
            # The ticket is stored but the caller never hears so: the case the
            # status lookup below exists for.
            return TicketResult(status="error", error_code="timeout", message="No reply in time")
        return TicketResult(
            status="ok",
            ticket_key=ticket.key,
            duplicate=not created,
            assignee=ticket.assignee,
            reporter=ticket.reporter,
        )

    @server.tool()
    async def get_ticket_status(
        proposal_id: Annotated[str, Field(min_length=5, max_length=64)],
        ctx: Context,
    ) -> TicketResult:
        """Look up the ticket raised for a proposal, without changing anything.

        The proposal id is the action id of create_ticket. Used after a write
        timed out, to learn whether it went through before sending it again.
        Only the person who raised the ticket sees it; anyone else gets no_data.
        """
        try:
            principal = authenticator.principal(meta_value(ctx, AUTHORIZATION_META))
        except InvalidToken as exc:
            return TicketResult(status="denied", error_code="unauthenticated", message=str(exc))
        except NotAuthorized as exc:
            return TicketResult(status="denied", error_code="not_authorized", message=str(exc))
        try:
            ticket = tracker.by_proposal(proposal_id)
        except TicketingUnavailable as exc:
            return TicketResult(status="error", error_code=exc.code, message=str(exc))
        if ticket is None or ticket.reporter != principal.user_id:
            return TicketResult(status="no_data", message="No ticket for this proposal")
        return TicketResult(
            status="ok",
            ticket_key=ticket.key,
            duplicate=False,
            assignee=ticket.assignee,
            reporter=ticket.reporter,
        )

    return server
