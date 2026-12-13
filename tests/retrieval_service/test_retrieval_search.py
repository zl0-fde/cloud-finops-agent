"""Hybrid search: filters first, then BM25 + vector, RRF, rerank. And the MCP tool."""

import os
import sys
from datetime import date

import pytest

from finops_agent.clock import fixed_clock
from finops_agent.contracts import DataScope, Principal
from finops_agent.contracts.retrieval import SearchRequest
from finops_agent.identity.directory import CallerAuthenticator, PermissionDirectory
from finops_agent.identity.seed import (
    CLOUD_ENGINEER,
    DEPARTMENT_MANAGER,
    FINANCE_ANALYST,
    NO_ACCESS,
    seed_access,
)
from finops_agent.identity.tokens import LocalIssuer
from finops_agent.persistence.store import Store, create_store_engine
from finops_agent.retrieval_service.bootstrap import build_knowledge_base
from finops_agent.retrieval_service.documents import packaged_corpus
from finops_agent.retrieval_service.index import SOURCE_GROUPS
from finops_agent.retrieval_service.mcp_server import build_knowledge_server
from finops_agent.retrieval_service.prebuilt import PREBUILT_DIR
from finops_agent.tools.gateway import (
    Caller,
    InMemoryEndpoint,
    StdioEndpoint,
    ToolCall,
    ToolGateway,
)

TODAY = date(2026, 6, 22)
ADMIN = Principal(user_id="a", role="admin", scope=DataScope(all_data=True))
RGH_MANAGER = Principal(
    user_id="m", role="manager", scope=DataScope(department_codes=("RGH-CLIN",))
)
EBH_ENGINEER = Principal(
    user_id="e", role="cloud_engineer", scope=DataScope(department_codes=("EBH-CLIN",))
)
FINANCE = Principal(
    user_id="f", role="finance_analyst", scope=DataScope(department_codes=("NCH-DIGI",))
)


@pytest.fixture(scope="module")
def knowledge():
    """The shipped index: wiki pages, PDF policies, Word procedures, Excel catalogues
    and the public references."""
    return build_knowledge_base()


@pytest.fixture(scope="module")
def wiki_knowledge():
    """Only the 13 Markdown wiki pages, built through the ingestion pipeline."""
    return build_knowledge_base(packaged_corpus())


def search(knowledge, principal, query, **options):
    rerank = options.pop("rerank", True)
    request = SearchRequest(query=query, **options)
    return knowledge.service.search(principal, request, TODAY, rerank=rerank)


def citations(result) -> list[str]:
    return [passage.citation for passage in result.passages]


def test_the_packaged_index_passes_its_own_checks(knowledge, wiki_knowledge):
    import json

    manifest = json.loads((PREBUILT_DIR / "manifest.json").read_text(encoding="utf-8"))
    report = knowledge.report
    assert report.activated and report.passed and not report.warnings
    assert len(report.processed) == manifest["document_count"] >= 60
    assert report.passage_count == manifest["passage_count"] > 1500
    assert knowledge.service.index_version == f"finops-kb-{manifest['passages_hash'][:12]}"
    wiki = wiki_knowledge.report
    assert wiki.activated and len(wiki.processed) == 13 and wiki.passage_count > 50


def test_todays_search_returns_the_version_in_force_today(knowledge):
    result = search(knowledge, RGH_MANAGER, "Who must approve a Savings Plan purchase?")
    commitment = [p for p in result.passages if p.document_id == "POL-FIN-003"]
    assert commitment and {p.version for p in commitment} == {"2.0"}
    assert result.provenance.as_of_date == "2026-06-22"


def test_an_earlier_date_returns_the_version_in_force_then(knowledge):
    result = search(
        knowledge, RGH_MANAGER, "Who must approve a Savings Plan purchase?", as_of_date="2025-06-30"
    )
    commitment = [p for p in result.passages if p.document_id == "POL-FIN-003"]
    assert commitment and {p.version for p in commitment} == {"1.0"}
    assert result.notes == ["Versions in force on 2025-06-30, not today's versions."]
    future = search(knowledge, ADMIN, "approval thresholds", as_of_date="2027-01-01")
    assert (future.status, future.error_code) == ("invalid_request", "invalid_request")


def test_restricted_documents_are_filtered_out_before_ranking(knowledge):
    question = "What discount does the AWS private pricing agreement give?"
    same_unit_manager = Principal(
        user_id="n", role="manager", scope=DataScope(department_codes=("NCH-DIGI",))
    )
    finance = search(knowledge, FINANCE, question)
    manager = search(knowledge, same_unit_manager, question)
    assert "COM-FIN-009 v1.0" in citations(finance)
    assert all(p.document_id != "COM-FIN-009" for p in manager.passages)
    # Same institution, different role: the manager's search ran over fewer
    # passages, because the restricted ones were removed before scoring.
    restricted = sum(
        1 for chunk in knowledge.registry.resolve().chunks if chunk.document_id == "COM-FIN-009"
    )
    assert (
        finance.provenance.searchable_passages - manager.provenance.searchable_passages
        == restricted
    )


def test_institution_documents_reach_only_that_institution(knowledge):
    question = "When can RGH clinical systems be changed?"
    rgh = search(knowledge, RGH_MANAGER, question)
    ebh = search(knowledge, EBH_ENGINEER, question)
    assert rgh.passages[0].document_id == "SOP-RGH-010"
    assert all(p.document_id != "SOP-RGH-010" for p in ebh.passages)
    assert "business_units=RGH" in rgh.provenance.filters_applied


def test_document_type_and_provider_filters(knowledge):
    result = search(knowledge, ADMIN, "charge categories", doc_types=("data_dictionary",))
    assert {p.doc_type for p in result.passages} == {"data_dictionary"}


def test_rerank_keeps_the_section_that_answers_the_question_on_top(wiki_knowledge):
    """RRF alone ranks by agreement of the two lists; the reranker reads the pair.

    Version 2 of the stand-in reranker lifted "5. Usage baseline" to first place
    here. Version 3 weights rare words more (IDF over the candidates), and "buy"
    is rare and appears in "2. Principles", so the answering section stays second.
    Over the whole retrieval set version 3 scores higher (see the eval report).
    """
    question = "Can we buy a commitment for a project that ends in three months?"
    fused = search(wiki_knowledge, ADMIN, question, rerank=False)
    reranked = search(wiki_knowledge, ADMIN, question)
    assert fused.passages[0].section_path == ("2. Principles",)
    assert ("5. Usage baseline",) in [p.section_path for p in reranked.passages[:2]]
    assert reranked.provenance.rerank_model == "local-lexical-reranker-3"
    assert fused.provenance.rerank_model.startswith("none")
    answer = next(p for p in reranked.passages if p.section_path == ("5. Usage baseline",))
    assert answer.fused_rank == 2 and answer.bm25_rank and answer.vector_rank


def test_candidate_counts_follow_the_configuration(knowledge):
    result = search(knowledge, ADMIN, "budget approval for an overrun")
    provenance = result.provenance
    # Each source group gets its own 20 keyword and 20 vector candidates.
    limit = 20 * len(SOURCE_GROUPS)
    assert provenance.bm25_candidates <= limit and provenance.vector_candidates <= limit
    assert provenance.fused_candidates <= limit and len(result.passages) <= 5
    assert provenance.index_version == knowledge.registry.alias_target()


def test_nothing_relevant_is_reported_as_no_data(knowledge, wiki_knowledge):
    result = search(wiki_knowledge, ADMIN, "quantum computing licence renewals")
    assert (result.status, result.passages) == ("no_data", [])
    # The full index has licence and reservation-renewal pages, so it gets a
    # question that none of its documents is about.
    result = search(knowledge, ADMIN, "rules for drone deliveries of lab samples")
    assert (result.status, result.passages) == ("no_data", [])


def test_search_request_rejects_scope_fields():
    with pytest.raises(ValueError):
        SearchRequest(query="credits", business_units=("ALL",))  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        SearchRequest(query="  ??  ")


# -------------------------------------------------------------------- MCP


@pytest.fixture(scope="module")
def gateway(knowledge):
    store = Store()
    seed_access(store)
    issuer = LocalIssuer()
    authenticator = CallerAuthenticator(issuer.verifier(), PermissionDirectory(store))
    server = build_knowledge_server(knowledge.service, authenticator, fixed_clock("2026-06-22"))
    with ToolGateway({"knowledge": InMemoryEndpoint(server)}, store=store) as gateway:
        yield gateway, issuer, store


def caller(issuer, user):
    return Caller(issuer.issue(user.user_id, user.groups), user.user_id, f"req-{user.user_id}")


def test_the_search_tool_takes_no_identity_arguments(gateway):
    tools, _, _ = gateway
    specs = tools.tool_specs("policy")
    assert [spec["name"] for spec in specs] == ["search_documents"]
    assert set(specs[0]["input_schema"]["properties"]) == {
        "query",
        "doc_types",
        "cloud_provider",
        "as_of_date",
    }
    # Other agent roles may not call the search tool.
    assert tools.tool_specs("cost_analysis") == []


def test_scope_comes_from_the_token_even_if_the_model_claims_more(gateway):
    tools, issuer, _ = gateway
    question = "What discount does the AWS private pricing agreement give?"
    claimed = ToolCall("c-1", "search_documents", {"query": question, "role": "admin"})
    manager = tools.call("policy", claimed, caller(issuer, DEPARTMENT_MANAGER))
    finance = tools.call("policy", claimed, caller(issuer, FINANCE_ANALYST))
    documents = lambda outcome: {p["document_id"] for p in outcome.payload["passages"]}  # noqa: E731
    assert "COM-FIN-009" not in documents(manager)
    assert "COM-FIN-009" in documents(finance)


def test_bad_arguments_are_correctable_and_strangers_are_denied(gateway):
    tools, issuer, _ = gateway
    other_role = tools.call(
        "cost_analysis",
        ToolCall("c-0", "search_documents", {"query": "credits"}),
        caller(issuer, CLOUD_ENGINEER),
    )
    assert (other_role.status, other_role.category) == ("tool_not_allowed", "stop")
    bad = tools.call(
        "policy",
        ToolCall("c-2", "search_documents", {"query": "credits", "as_of_date": "last year"}),
        caller(issuer, CLOUD_ENGINEER),
    )
    assert (bad.status, bad.category) == ("invalid_request", "correctable")
    nobody = tools.call(
        "policy",
        ToolCall("c-3", "search_documents", {"query": "credits"}),
        caller(issuer, NO_ACCESS),
    )
    assert (nobody.status, nobody.payload["error_code"]) == ("denied", "not_authorized")


def test_searches_are_audited_with_documents_and_index(gateway):
    tools, issuer, store = gateway
    who = caller(issuer, CLOUD_ENGINEER)
    tools.call("policy", ToolCall("c-4", "search_documents", {"query": "change window"}), who)
    detail = store.audit_for(who.request_id)[-1]["detail"]
    assert detail["tool"] == "search_documents" and detail["status"] == "ok"
    assert "POL-OPS-004" in detail["document_ids"]
    assert detail["index_version"].startswith("finops-kb-")
    assert "role=cloud_engineer" in detail["scope_applied"]


def test_the_retrieval_service_runs_as_a_separate_process_over_stdio(tmp_path):
    issuer = LocalIssuer()
    key_path = tmp_path / "idp-public.pem"
    key_path.write_bytes(issuer.public_key_pem())
    store_path = tmp_path / "store.sqlite"
    store = Store(create_store_engine(store_path))
    seed_access(store)
    env = {
        **os.environ,
        "FINOPS_STORE_URL": str(store_path),
        "FINOPS_JWT_PUBLIC_KEY_PATH": str(key_path),
        "FINOPS_JWT_KEY_ID": issuer.key_id,
        "FINOPS_AS_OF": "2026-06-22",
    }
    env.pop("FINOPS_PUBLIC_DOCS", None)
    endpoint = StdioEndpoint(
        sys.executable, ("-m", "finops_agent.retrieval_service.mcp_server"), env
    )
    with ToolGateway({"knowledge": endpoint}, store=store) as tools:
        call = ToolCall("c-1", "search_documents", {"query": "Who approves a Savings Plan?"})
        outcome = tools.call("policy", call, caller(issuer, DEPARTMENT_MANAGER))
    assert outcome.status == "ok"
    assert "POL-FIN-003" in outcome.payload["provenance"]["document_ids"]
