"""P7: a revoked policy version stops being used at once, through the whole agent.

Production scenario (source: project notes, comparison 2.4 / Q030): a policy is
withdrawn in the knowledge base, but answers keep quoting it until the index is
rebuilt. Here the revocation takes effect on the next question, for today's and
for historical questions, is named in the answer, survives a switch back to an
older index, and changes the version bundle so a trace shows what was in force.
The revocation list itself is tested in test_revocation_list.py.
"""

import pytest

from finops_agent.checks.citations import validate_policy_answer
from finops_agent.identity.seed import DEPARTMENT_MANAGER
from finops_agent.runtime.local import build_local_runtime

TODAY_QUESTION = "Who must approve a Savings Plan purchase?"
HISTORY_QUESTION = "Who had to approve a Savings Plan purchase in June 2025?"


@pytest.fixture
def runtime(gold_path):
    with build_local_runtime(gold_path, as_of="2026-06-22") as local:
        yield local


def _ask(runtime, question):
    return runtime.service.ask(runtime.token_for(DEPARTMENT_MANAGER), question)


def test_a_revoked_version_is_not_cited_on_the_next_question(runtime):
    before = _ask(runtime, TODAY_QUESTION)
    assert "[POL-FIN-003 v2.0]" in before.answer
    runtime.knowledge.service.revoke("POL-FIN-003", "2.0", reason="wrong threshold")
    after = _ask(runtime, TODAY_QUESTION)
    assert "[POL-FIN-003 v2.0]" not in after.answer
    assert "Up to SGD 100,000: Head of FinOps" not in after.answer
    assert "POL-FIN-003 v2.0 was revoked" in after.answer
    assert after.validation["passed"] is True


def test_a_historical_question_does_not_bring_a_revoked_version_back(runtime):
    runtime.knowledge.service.revoke("POL-FIN-003", "1.0", reason="published in error")
    answer = _ask(runtime, HISTORY_QUESTION).answer or ""
    assert "[POL-FIN-003 v1.0]" not in answer
    assert "POL-FIN-003 v1.0 was revoked" in answer


def test_unrevoking_restores_the_version(runtime):
    service = runtime.knowledge.service
    service.revoke("POL-FIN-003", "2.0", reason="check")
    service.unrevoke("POL-FIN-003", "2.0", reason="revoked by mistake")
    assert "[POL-FIN-003 v2.0]" in _ask(runtime, TODAY_QUESTION).answer


def test_the_version_bundle_records_the_revocation(runtime):
    before = runtime.service.versions()
    runtime.knowledge.service.revoke("POL-FIN-003", "2.0", reason="check")
    after = runtime.service.versions()
    assert after["bundle_id"] != before["bundle_id"]
    assert "+rev-" in after["index_version"]


def test_an_answer_that_hides_the_revocation_is_rejected_and_rewritten(runtime):
    runtime.knowledge.service.revoke("POL-FIN-003", "2.0", reason="check")
    runtime.sonnet.queue_fault("policy_answer", "hide_revocation")
    response = _ask(runtime, TODAY_QUESTION)
    first = response.validation["attempts"][0]["violations"]
    assert "revocation_not_disclosed" in [item["code"] for item in first]
    assert response.validation["passed"] is True
    assert "POL-FIN-003 v2.0 was revoked" in response.answer


def test_the_check_needs_both_the_document_and_the_word_revoked():
    note = "POL-FIN-003 v2.0 was revoked on 2026-11-29 and is not used (check)."
    passages = [
        {
            "document_id": "MTX-FIN-050",
            "version": "2026.2",
            "text": "Commitment purchase",
            "section_path": ["Commitment purchase"],
            "title": "Approval Matrix",
        }
    ]
    cited = "Approval Matrix [MTX-FIN-050 v2026.2]."

    def codes(text):
        report = validate_policy_answer(text, passages=passages, notes=[note])
        return [item.code for item in report.violations]

    assert "revocation_not_disclosed" in codes(cited)
    assert "revocation_not_disclosed" in codes(f"{cited} POL-FIN-003 does not apply.")
    disclosed = f"POL-FIN-003 v2.0 was revoked on 2026-11-29. {cited}"
    assert codes(disclosed) == []  # its date and version are not "invented figures"
