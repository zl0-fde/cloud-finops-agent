"""P6: drafts waiting for review survive a restart, or expire cleanly when they cannot.

Production scenario (rebuild): the hosted runtime kept LangGraph checkpoints in
memory, so when a session ended the drafts waiting for review were lost and a
later "submit" got a bare "nothing to resume". With a durable checkpoint the
review resumes after a restart. When the checkpoint is gone but the store still
holds the drafts, they are marked expired, no ticket can be raised from them,
and the person is told to ask again.
"""

import dataclasses
import sqlite3

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from finops_agent.identity.seed import CLOUD_ENGINEER, DEPARTMENT_MANAGER
from finops_agent.persistence.store import Store
from finops_agent.runtime.local import build_local_runtime
from finops_agent.runtime.service import AgentService, NothingToResume
from finops_agent.synthetic.scenarios import ENDING_PROJECT

QUESTION = f"How can we save money on {ENDING_PROJECT.project_id}?"
SUBMIT = {"action": "submit"}


def _wait_for_review(runtime):
    token = runtime.token_for(CLOUD_ENGINEER)
    response = runtime.service.ask(token, QUESTION)
    assert response.status == "waiting_for_review"
    return response


def test_a_review_resumes_after_a_restart_with_a_durable_checkpoint(gold_path, tmp_path):
    paths = {"store_url": tmp_path / "store.db", "checkpoint_path": tmp_path / "checkpoints.db"}
    with build_local_runtime(gold_path, as_of="2026-06-22", **paths) as first:
        waiting = _wait_for_review(first)
    with build_local_runtime(gold_path, as_of="2026-06-22", **paths) as second:
        token = second.token_for(CLOUD_ENGINEER)
        done = second.service.review(token, waiting.thread_id, SUBMIT)
        assert done.status == "completed"
        [ticket] = second.tickets.all()
        proposal = second.store.get_proposal(waiting.proposals[0]["proposal_id"])
        assert (proposal["status"], proposal["ticket_key"]) == ("submitted", ticket.key)


def test_lost_checkpoints_expire_the_drafts_instead_of_failing_silently(gold_path, tmp_path):
    store_url = tmp_path / "store.db"  # durable store, in-memory checkpoints
    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=store_url) as first:
        waiting = _wait_for_review(first)
    proposal_id = waiting.proposals[0]["proposal_id"]
    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=store_url) as second:
        token = second.token_for(CLOUD_ENGINEER)
        response = second.service.review(token, waiting.thread_id, SUBMIT)
        assert (response.status, response.outcome) == ("expired", "checkpoint_lost")
        assert proposal_id in response.answer and "Ask the question again" in response.answer
        assert second.tickets.all() == []
        assert second.store.get_proposal(proposal_id)["status"] == "expired"
        events = [e["event_type"] for e in second.store.audit_for(waiting.request_id)]
        assert "proposals_expired" in events
        # Nothing is left to expire: a second attempt is a plain "nothing to resume".
        with pytest.raises(NothingToResume):
            second.service.review(token, waiting.thread_id, SUBMIT)


def test_another_user_learns_nothing_about_an_orphaned_thread(gold_path, tmp_path):
    store_url = tmp_path / "store.db"
    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=store_url) as first:
        waiting = _wait_for_review(first)
    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=store_url) as second:
        other = second.token_for(DEPARTMENT_MANAGER)
        with pytest.raises(NothingToResume):
            second.service.review(other, waiting.thread_id, SUBMIT)
        assert second.store.get_proposal(waiting.proposals[0]["proposal_id"])["status"] == "draft"


def test_a_clarification_without_its_checkpoint_is_still_nothing_to_resume(gold_path, tmp_path):
    store_url = tmp_path / "store.db"
    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=store_url) as first:
        token = first.token_for(CLOUD_ENGINEER)
        asked = first.service.ask(token, f"How much did {ENDING_PROJECT.project_id} cost?")
        assert asked.status == "waiting_for_input"
    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=store_url) as second:
        with pytest.raises(NothingToResume):
            second.service.reply(second.token_for(CLOUD_ENGINEER), asked.thread_id, "May 2026")


@pytest.mark.parametrize("kind", ["sql", "dynamodb"])
def test_drafts_expire_the_same_way_on_both_stores(gold_path, kind):
    """The expiry uses only the Store interface, so the DynamoDB store behaves the same."""
    if kind == "dynamodb":
        dynamodb = pytest.importorskip("finops_agent.persistence.dynamodb")
        store = dynamodb.DynamoStore(dynamodb.MemoryKV())
    else:
        store = Store()
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        draft = {"proposal_id": "PRO-ORPHAN01", "recommendation_id": "REC-0103-IDLE"}
        store.save_task(
            request_id="req-orphan",
            thread_id="t-orphan",
            user_id=CLOUD_ENGINEER.user_id,
            status="waiting_for_review",
            question=QUESTION,
            intent="optimization",
        )
        store.save_proposal(
            draft, request_id="req-orphan", thread_id="t-orphan", user_id=CLOUD_ENGINEER.user_id
        )
        deps = dataclasses.replace(runtime.service._deps, store=store)
        empty_checkpoints = SqliteSaver(sqlite3.connect(":memory:", check_same_thread=False))
        service = AgentService(deps, runtime.issuer.verifier(), empty_checkpoints)
        response = service.review(runtime.token_for(CLOUD_ENGINEER), "t-orphan", SUBMIT)
        assert response.status == "expired"
        assert store.get_proposal("PRO-ORPHAN01")["status"] == "expired"
