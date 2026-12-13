"""Synonyms, glossary abbreviations and internal-first order for governance questions."""

from datetime import date

from finops_agent.contracts import DataScope, Principal
from finops_agent.contracts.retrieval import SearchRequest
from finops_agent.retrieval_service.bootstrap import build_knowledge_base
from finops_agent.retrieval_service.documents import Block, make_document, packaged_corpus
from finops_agent.retrieval_service.revocation import RevocationList
from finops_agent.retrieval_service.vocabulary import Vocabulary, is_governance_question

ADMIN = Principal(user_id="a", role="admin", scope=DataScope(all_data=True))
TODAY = date(2026, 6, 22)


def glossary() -> object:
    header = ("Term", "Expansion", "Provider")
    return make_document(
        blocks=(
            Block("heading", "Glossary", level=2),
            Block("record", rows=(header, ("RI", "Reserved Instance", "AWS"))),
            Block("record", rows=(header, ("SP", "Savings Plan", "AWS"))),
            Block("record", rows=(header, ("Coverage", "Commitment coverage", "AWS"))),
        ),
        document_id="GLO-T-001", version="1", title="Glossary", doc_type="data_dictionary",
        source_format="xlsx",
    )  # fmt: skip


def vendor_page() -> object:
    blocks = tuple(
        block
        for part in range(6)
        for block in (
            Block("heading", f"Buying Savings Plans part {part}", level=2),
            Block("paragraph", "Who can buy a Savings Plan: approve purchases of Savings Plans in "
                               "the console. Savings Plan purchase approval in AWS Organizations."),
        )
    )  # fmt: skip
    return make_document(
        blocks=blocks, document_id="PUB-AWS-SP", version="2026-10-11", title="Savings Plans",
        doc_type="vendor_reference", cloud_provider="AWS", source_format="html",
    )  # fmt: skip


def test_the_glossary_and_the_verb_list_give_one_vocabulary():
    from finops_agent.retrieval_service.chunking import chunk_document

    vocabulary = Vocabulary.from_chunks(chunk_document(glossary()))
    assert sorted(vocabulary.pairs) == [("RI", "Reserved Instance"), ("SP", "Savings Plan")]
    assert vocabulary.canonical("Who signs off on Reserved Instances?") == "Who approve on RI?"
    assert vocabulary.canonical("Can we skip the sign-off?") == "Can we without the approve?"
    assert "Reserved Instance" in vocabulary.expand("Who buys an RI?")
    # Words that only contain an abbreviation are left alone.
    assert vocabulary.canonical("a spreadsheet of skipjack") == "a spreadsheet of skipjack"


def test_governance_questions_are_recognised():
    assert is_governance_question("Who signs off on buying a Reserved Instance?")
    assert is_governance_question("Can we skip approval for a small Savings Plan?")
    assert is_governance_question("Back in June 2025, who had to approve a Savings Plan?")
    assert not is_governance_question("How does S3 Intelligent-Tiering move objects?")
    assert not is_governance_question("Memory of an m6i.2xlarge")


def test_internal_policy_comes_before_vendor_pages_for_a_governance_question():
    knowledge = build_knowledge_base(
        [*packaged_corpus(), glossary(), vendor_page()], revocations=RevocationList()
    )
    result = knowledge.service.search(
        ADMIN, SearchRequest(query="Who signs off on buying a Savings Plan?"), TODAY
    )
    documents = [passage.document_id for passage in result.passages]
    assert "POL-FIN-003" in documents and "PUB-AWS-SP" in documents
    assert documents.index("POL-FIN-003") < documents.index("PUB-AWS-SP")
    assert "order=internal_first" in result.provenance.filters_applied
    # A question about how a product works keeps plain score order.
    plain = knowledge.service.search(
        ADMIN, SearchRequest(query="How do you buy Savings Plans in the console?"), TODAY
    )
    assert "order=internal_first" not in plain.provenance.filters_applied
