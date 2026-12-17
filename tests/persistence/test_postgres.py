"""The same records on PostgreSQL: business tables, checkpoints and long-term memory.

These tests need a real server and run only when FINOPS_TEST_POSTGRES_URL is set
(CI starts a Postgres service for them), for example:

    FINOPS_TEST_POSTGRES_URL=postgresql://finops:finops@127.0.0.1:5432/finops_test

Every test works in its own schema, so they can share one database.
"""

import os
import uuid

import pytest

from finops_agent.identity.seed import CLOUD_ENGINEER, PROJECT_OWNER, seed_access
from finops_agent.memory import Preferences, UserMemory
from finops_agent.persistence.backends import open_persistence, psycopg_url
from finops_agent.persistence.store import access_grants, sqlalchemy_url
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import COST_BASIS, ENDING_PROJECT

URL = os.environ.get("FINOPS_TEST_POSTGRES_URL", "").strip()
pytestmark = pytest.mark.skipif(not URL, reason="FINOPS_TEST_POSTGRES_URL is not set")


def test_url_forms():
    assert sqlalchemy_url("postgresql://u@h/db") == "postgresql+psycopg://u@h/db"
    assert sqlalchemy_url("postgres://u@h/db") == "postgresql+psycopg://u@h/db"
    assert sqlalchemy_url("sqlite:///x.db") == "sqlite:///x.db"
    assert psycopg_url("postgresql+psycopg://u@h/db") == "postgresql://u@h/db"


@pytest.fixture
def database():
    """A URL that points at a fresh schema, dropped afterwards."""
    import psycopg

    schema = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(URL, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    separator = "&" if "?" in URL else "?"
    yield f"{URL}{separator}options=-csearch_path%3D{schema}"
    with psycopg.connect(URL, autocommit=True) as connection:
        connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_business_tables_grants_and_memory_persist_across_connections(database):
    with open_persistence(database) as first:
        seed_access(first.store)
        seed_access(first.store)  # a second start: no duplicates
        first.store.save_task(request_id="req-1", thread_id="t", user_id="u-1",
                              status="completed", question="q", project_id="PRJ-0101")  # fmt: skip
        first.store.audit("req-1", "u-1", "workflow", "completed", {"token": "secret"})
        UserMemory(first.memory).set_preferences(
            "fiona.tan", Preferences(default_project_id="PRJ-0101", default_cost_basis="list_cost")
        )
        assert first.memory.index_config is None  # no embedding index on memory

    with open_persistence(database) as second:
        with second.store.engine.connect() as connection:
            assert len(connection.execute(access_grants.select()).all()) == 5
        assert second.store.get_task("req-1")["project_id"] == "PRJ-0101"
        assert second.store.audit_for("req-1")[0]["detail"] == {"token": "[redacted]"}
        assert list(second.store.questions_since("2000-01-01")) == ["u-1"]
        memory = UserMemory(second.memory)
        assert memory.preferences("fiona.tan").default_cost_basis == "list_cost"
        assert memory.users() == ["fiona.tan"]


def test_a_draft_waiting_for_review_can_be_submitted_after_a_restart(gold_path, database):
    """Step 2 of the plan: the API container is replaced while a draft waits.

    Nothing the review needs is in the process: the paused thread is a Postgres
    checkpoint and the draft a Postgres row. The second runtime has a new signing
    key (as a restarted container does), so the user signs in again; the thread is
    theirs by user id, not by token.
    """
    question = f"How can we save money on {ENDING_PROJECT.project_id}?"
    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=database) as before:
        waiting = before.service.ask(before.token_for(CLOUD_ENGINEER), question)
        assert waiting.status == "waiting_for_review"
        drafts = [p["proposal_id"] for p in waiting.proposals if p["status"] == "draft"]
        assert drafts
        old_token = before.token_for(CLOUD_ENGINEER)

    with build_local_runtime(gold_path, as_of="2026-06-22", store_url=database) as after:
        from finops_agent.identity.tokens import InvalidToken

        with pytest.raises(InvalidToken):  # the old container's token is worthless
            after.service.review(old_token, waiting.thread_id, {"action": "submit"})
        # Another user cannot pick the thread up, even with its id.
        from finops_agent.runtime.service import NothingToResume

        with pytest.raises(NothingToResume):
            after.service.review(
                after.token_for(PROJECT_OWNER), waiting.thread_id, {"action": "submit"}
            )

        done = after.service.review(
            after.token_for(CLOUD_ENGINEER),
            waiting.thread_id,
            {"action": "submit", "proposal_ids": drafts},
        )
        assert (done.status, done.review["action"]) == ("completed", "submit")
        [ticket] = after.tickets.all()
        assert ticket.reporter == CLOUD_ENGINEER.user_id
        stored = after.store.get_proposal(drafts[0])
        assert (stored["status"], stored["ticket_key"]) == ("submitted", ticket.key)
        # Submitting again does nothing: the thread is finished.
        with pytest.raises(NothingToResume):
            after.service.review(
                after.token_for(CLOUD_ENGINEER), waiting.thread_id, {"action": "submit"}
            )


def test_a_clarification_resumes_and_memory_is_used_on_postgres(gold_path, database):
    with build_local_runtime(gold_path, as_of=COST_BASIS.as_of, store_url=database) as before:
        token = before.token_for(PROJECT_OWNER)
        before.service.set_preferences(token, default_project_id=COST_BASIS.project_id)
        waiting = before.service.ask(token, "Why is it up again?")
        assert waiting.clarification["source"] == "memory"

    with build_local_runtime(gold_path, as_of=COST_BASIS.as_of, store_url=database) as after:
        token = after.token_for(PROJECT_OWNER)
        resumed = after.service.reply(token, waiting.thread_id, "yes")
        assert resumed.params["project_id"] == COST_BASIS.project_id
        assert after.service.memory(token)["preferences"]["default_project_id"] == (
            COST_BASIS.project_id
        )


def test_workers_starting_together_on_a_new_database_do_not_race(database):
    """Seen in a load test: four workers on a fresh database failed in LangGraph's
    own setup(), each inserting the same migration row."""
    import threading

    errors: list[BaseException] = []

    def start():
        try:
            open_persistence(database).close()
        except BaseException as exc:  # noqa: BLE001 - collected for the assertion
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
