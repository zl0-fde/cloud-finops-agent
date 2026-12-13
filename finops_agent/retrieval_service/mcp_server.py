"""The retrieval service as an MCP server.

Agents see one tool. It takes no user, role or business unit: the caller is
resolved from the access token in the request metadata, and the documents the
caller may read are filtered before anything is ranked.

No ``from __future__ import annotations`` here: FastMCP inspects the real
annotation objects to find the ``Context`` parameter.
"""

import logging
from typing import Annotated

import anyio
from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field, ValidationError

from finops_agent.clock import Clock, system_clock
from finops_agent.contracts.retrieval import RetrievalResult, SearchRequest
from finops_agent.identity.directory import CallerAuthenticator, NotAuthorized
from finops_agent.identity.tokens import InvalidToken
from finops_agent.query_service.periods import business_today
from finops_agent.retrieval_service.service import RetrievalService
from finops_agent.tools.context import AUTHORIZATION_META, meta_value

SERVER_NAME = "finops-knowledge"


def _invalid(error: ValidationError) -> RetrievalResult:
    # Field names and reasons only. Input values are left out of the message.
    problems = "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or 'request'}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    )
    return RetrievalResult(status="invalid_request", error_code="invalid_request", message=problems)


def build_knowledge_server(
    service: RetrievalService,
    authenticator: CallerAuthenticator,
    clock: Clock = system_clock,
) -> FastMCP:
    logging.getLogger("mcp.server").setLevel(logging.WARNING)
    server = FastMCP(SERVER_NAME)

    @server.tool()
    async def search_documents(
        query: Annotated[
            str,
            Field(description="The question or the terms to look for, in the user's words"),
        ],
        ctx: Context,
        doc_types: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Limit to document types: internal_policy, sop, commercial_terms, "
                    "data_dictionary, vendor_reference, finops_framework, healthcare_governance, "
                    "resource_catalog"
                )
            ),
        ] = None,
        cloud_provider: Annotated[
            str | None, Field(description="AWS, AZURE or ONPREM, when the question is about one")
        ] = None,
        as_of_date: Annotated[
            str | None,
            Field(
                description=(
                    "YYYY-MM-DD. Only when the user asks what applied on an earlier date; "
                    "leave empty for the versions in force today"
                )
            ),
        ] = None,
    ) -> RetrievalResult:
        """Search policies, procedures and reference documents the caller may read.

        Returns up to five passages, each with its document id, version, section
        and effective dates. Superseded versions are not returned unless
        as_of_date asks for an earlier date. Status "no_data" means nothing
        relevant was found: say so instead of answering from memory.
        """
        try:
            principal = authenticator.principal(meta_value(ctx, AUTHORIZATION_META))
        except InvalidToken as exc:
            return RetrievalResult(status="denied", error_code="unauthenticated", message=str(exc))
        except NotAuthorized as exc:
            return RetrievalResult(status="denied", error_code="not_authorized", message=str(exc))
        try:
            request = SearchRequest(
                query=query,
                doc_types=tuple(doc_types or ()),
                cloud_provider=cloud_provider,
                as_of_date=as_of_date,
            )
        except ValidationError as error:
            return _invalid(error)
        as_of = business_today(clock())
        return await anyio.to_thread.run_sync(service.search, principal, request, as_of)

    return server


def main() -> None:
    """Run the retrieval service as its own process, speaking MCP over stdio.

    The index is built at start-up from the packaged documents. Like the query
    service, the process verifies the token on every call itself.
    """
    import os
    from pathlib import Path

    from cryptography.hazmat.primitives import serialization

    from finops_agent.clock import fixed_clock
    from finops_agent.identity.directory import PermissionDirectory
    from finops_agent.identity.tokens import DEFAULT_AUDIENCE, DEFAULT_ISSUER, JwtVerifier
    from finops_agent.persistence.store import Store, create_store_engine
    from finops_agent.retrieval_service.bootstrap import build_knowledge_base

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
    public_root = os.environ.get("FINOPS_PUBLIC_DOCS")
    knowledge = build_knowledge_base(public_docs=Path(public_root) if public_root else None)
    build_knowledge_server(knowledge.service, authenticator, clock).run("stdio")


if __name__ == "__main__":
    main()
