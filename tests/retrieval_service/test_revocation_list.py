"""The revocation list: immediate effect, persistence, rollback and rebuilds.

Scenario tests (Golden questions, the end-to-end revocation of POL-FIN-003)
live in test_revocation.py, written by the evaluation work.
"""

import json
from datetime import date
from pathlib import Path

import pytest

from finops_agent.contracts import DataScope, Principal
from finops_agent.contracts.retrieval import SearchRequest
from finops_agent.retrieval_service.bootstrap import KnowledgeBaseNotReady, build_knowledge_base
from finops_agent.retrieval_service.documents import packaged_corpus
from finops_agent.retrieval_service.prebuilt import build, load_prebuilt
from finops_agent.retrieval_service.revocation import (
    REVOCATIONS_ENV,
    RevocationError,
    RevocationList,
)

TODAY = date(2026, 6, 22)
ADMIN = Principal(user_id="a", role="admin", scope=DataScope(all_data=True))
MANAGER = Principal(user_id="m", role="manager", scope=DataScope(department_codes=("NCH-DIGI",)))
APPROVAL = "Who must approve a Savings Plan purchase?"


def search(knowledge, query=APPROVAL, principal=ADMIN, **options):
    return knowledge.service.search(principal, SearchRequest(query=query, **options), TODAY)


def citations(result) -> set[str]:
    return {passage.citation for passage in result.passages}


@pytest.fixture
def knowledge():
    return build_knowledge_base(packaged_corpus(), revocations=RevocationList())


def test_a_revoked_version_leaves_the_next_search_with_a_note(knowledge):
    assert "POL-FIN-003 v2.0" in citations(search(knowledge))
    before = knowledge.service.index_version
    knowledge.service.revoke("POL-FIN-003", "2.0", reason="wrong thresholds", by="finance")
    result = search(knowledge)
    assert "POL-FIN-003 v2.0" not in citations(result)
    assert any("POL-FIN-003 v2.0 was revoked" in note for note in result.notes)
    revision = knowledge.service.revocations.version
    assert revision.startswith("rev-1-")
    assert result.provenance.revocation_version == revision
    assert knowledge.service.index_version == f"{before}+{revision}"
    assert "revoked=1" in result.provenance.filters_applied
    # The rule in force on an earlier date is a different version and still found.
    earlier = search(knowledge, as_of_date="2025-06-30")
    assert "POL-FIN-003 v1.0" in citations(earlier)


def test_modes_decide_whether_earlier_dates_still_see_the_version(knowledge):
    knowledge.service.revoke("POL-FIN-003", "1.0", reason="never valid")
    assert "POL-FIN-003 v1.0" not in citations(search(knowledge, as_of_date="2025-06-30"))
    knowledge.service.unrevoke("POL-FIN-003", "1.0", reason="restored")
    knowledge.service.revoke(
        "POL-FIN-003",
        "1.0",
        reason="withdrawn later",
        revoked_at="2025-09-01T00:00:00+00:00",
        mode="from_revoked_at",
    )
    assert "POL-FIN-003 v1.0" in citations(search(knowledge, as_of_date="2025-06-30"))
    assert "POL-FIN-003 v1.0" not in citations(search(knowledge, as_of_date="2025-10-01"))


def test_unrevoke_restores_and_both_entries_stay_in_the_log(knowledge):
    knowledge.service.revoke("POL-FIN-003", None, reason="all versions withdrawn")
    assert not {c for c in citations(search(knowledge)) if c.startswith("POL-FIN-003")}
    knowledge.service.unrevoke("POL-FIN-003", None, reason="mistake")
    assert "POL-FIN-003 v2.0" in citations(search(knowledge))
    log = knowledge.service.revocations.entries
    assert [entry.action for entry in log] == ["revoke", "unrevoke"]
    with pytest.raises(RevocationError):
        knowledge.service.unrevoke("POL-FIN-003", None, reason="twice")


def test_a_rollback_to_an_older_index_is_still_filtered(knowledge):
    old = knowledge.registry.alias_target()
    rebuilt = knowledge.pipeline.run(packaged_corpus())
    assert rebuilt.activated and knowledge.registry.alias_target() != old
    knowledge.service.revoke("POL-FIN-003", "2.0", reason="wrong thresholds")
    knowledge.registry.rollback()
    assert knowledge.registry.alias_target() == old
    assert "POL-FIN-003 v2.0" not in citations(search(knowledge))


def test_a_note_never_names_a_document_the_caller_cannot_read(knowledge):
    knowledge.service.revoke("COM-FIN-009", "1.0", reason="contract renegotiated")
    question = "What discount does the AWS private pricing agreement give?"
    manager = search(knowledge, question, MANAGER)
    assert not any("COM-FIN-009" in note for note in manager.notes)
    assert any("COM-FIN-009" in note for note in search(knowledge, question).notes)


def test_the_list_is_replayed_from_its_file_and_a_damaged_file_stops_the_start(
    tmp_path: Path, monkeypatch
):
    path = tmp_path / "revocations.jsonl"
    first = RevocationList(path)
    first.revoke("POL-FIN-003", "2.0", reason="wrong thresholds")
    replayed = RevocationList(path)
    assert [item.label for item in replayed.active()] == ["POL-FIN-003 v2.0"]
    assert replayed.version == first.version

    monkeypatch.setenv(REVOCATIONS_ENV, str(path))
    knowledge = build_knowledge_base(packaged_corpus())
    assert "POL-FIN-003 v2.0" not in citations(search(knowledge))
    assert any("POL-FIN-003 v2.0 is revoked" in w for w in knowledge.report.warnings)

    path.write_text(path.read_text(encoding="utf-8") + "{not json\n", encoding="utf-8")
    with pytest.raises(KnowledgeBaseNotReady, match="revocation list cannot be read"):
        build_knowledge_base(packaged_corpus())


def test_a_rebuild_leaves_revoked_versions_out_and_records_them(tmp_path: Path):
    docs_root = tmp_path / "docs"
    docs_root.mkdir()
    revocations = RevocationList()
    revocations.revoke("POL-FIN-003", "2.0", reason="wrong thresholds")
    manifest = build(docs_root, tmp_path / "prebuilt", revocations=revocations)
    assert [item["document"] for item in manifest["revoked"]] == ["POL-FIN-003 v2.0"]
    assert manifest["revocation_version"] == revocations.version
    loaded = load_prebuilt("local-hashing-1024", tmp_path / "prebuilt")
    assert ("POL-FIN-003", "2.0") not in {(c.document_id, c.version) for c in loaded.chunks}
    assert ("POL-FIN-003", "1.0") in {(c.document_id, c.version) for c in loaded.chunks}
    load_prebuilt.cache_clear()
    assert json.loads((tmp_path / "prebuilt" / "manifest.json").read_text("utf-8"))["revoked"]


def test_a_revocation_needs_an_id_and_a_reason():
    with pytest.raises(RevocationError):
        RevocationList().revoke("POL-FIN-003", "2.0", reason=" ")
    with pytest.raises(RevocationError):
        RevocationList().revoke("POL-FIN-003", "2.0", reason="x", mode="later")  # type: ignore[arg-type]
