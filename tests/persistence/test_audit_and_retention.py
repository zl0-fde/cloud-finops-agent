"""Tamper evidence for the audit trail, and the retention policy."""

import os
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update

from finops_agent.persistence.audit_chain import verify
from finops_agent.persistence.retention import BLANKED, RetentionPolicy, apply
from finops_agent.persistence.store import (
    Store,
    audit_events,
    create_store_engine,
    tasks,
    user_daily_usage,
)

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


def events(store, n, prefix="r"):
    for index in range(n):
        store.audit(f"{prefix}{index}", "u", "workflow", "step", {"n": index})


def test_an_untouched_chain_verifies():
    store = Store()
    events(store, 5)
    result = verify(store.engine)
    assert result["ok"] and result["checked"] == 5 and len(result["latest_hash"]) == 64


@pytest.mark.parametrize("tamper", ["edit", "delete", "insert", "rehash_one"])
def test_any_change_to_the_trail_is_found(tamper):
    store = Store()
    events(store, 6)
    with store.engine.begin() as connection:
        if tamper == "edit":
            connection.execute(update(audit_events).where(audit_events.c.id == 3)
                               .values(detail='{"n": 99}'))  # fmt: skip
        elif tamper == "delete":
            connection.execute(text("DELETE FROM audit_events WHERE id = 3"))
        elif tamper == "insert":
            connection.execute(audit_events.insert().values(
                request_id="x", occurred_at="2026-01-01", user_id="u", actor="a",
                event_type="forged", detail="{}", prev_hash="0" * 64, hash="1" * 64))  # fmt: skip
        else:  # rewrite one event and recompute its own hash: the next link breaks
            from finops_agent.persistence.audit_chain import event_hash

            row = dict(connection.execute(select(audit_events).where(audit_events.c.id == 3))
                       .mappings().one())  # fmt: skip
            row["detail"] = '{"n": 99}'
            connection.execute(update(audit_events).where(audit_events.c.id == 3).values(
                detail=row["detail"], hash=event_hash(row["prev_hash"], row)))  # fmt: skip
    result = verify(store.engine)
    assert not result["ok"] and result["broken_at"] is not None


def test_events_from_before_the_chain_are_skipped_and_retention_keeps_it_checkable():
    store = Store()
    with store.engine.begin() as connection:
        connection.execute(audit_events.insert().values(
            request_id="old", occurred_at="2019-01-01T00:00:00.000+00:00", user_id="u",
            actor="a", event_type="legacy", detail="{}"))  # fmt: skip
    events(store, 4)
    assert verify(store.engine)["ok"]
    # Retention deletes the oldest chained event: the rest is still checked.
    with store.engine.begin() as connection:
        chained = select(audit_events.c.id).where(audit_events.c.hash.is_not(None))
        first = connection.execute(chained.order_by(audit_events.c.id).limit(1)).scalar()
        connection.execute(text(f"DELETE FROM audit_events WHERE id <= {first}"))
    result = verify(store.engine)
    assert result["ok"] and result["checked"] == 3


def make_task(store, request_id, days_old, thread="t"):
    store.save_task(request_id=request_id, thread_id=thread, user_id="u", status="completed",
                    question="How much did PRJ-0101 cost?", answer="SGD 1.00")  # fmt: skip
    stamp = (NOW - timedelta(days=days_old)).isoformat(timespec="milliseconds")
    with store.engine.begin() as connection:
        connection.execute(update(tasks).where(tasks.c.request_id == request_id)
                           .values(created_at=stamp))  # fmt: skip
    store.save_evidence(request_id, "fact", [{"fact_id": f"f-{request_id}"}])


class Checkpoints:
    def __init__(self):
        self.deleted = []

    def delete_thread(self, thread_id):
        self.deleted.append(thread_id)


def test_retention_blanks_text_then_deletes_and_keeps_business_records():
    store = Store()
    make_task(store, "fresh", 10)
    make_task(store, "older", 200)
    make_task(store, "ancient", 500, thread="t-old")
    store.save_proposal({"proposal_id": "PRO-1", "recommendation_id": "R"},
                        request_id="ancient", thread_id="t-old", user_id="u")  # fmt: skip
    store.add_usage("u", "2026-01-01", requests=1)
    store.add_usage("u", "2026-12-16", requests=1)
    checkpoints = Checkpoints()

    preview = apply(store, RetentionPolicy(), NOW, checkpointer=checkpoints, dry_run=True)
    assert preview["tasks_deleted"] == 1 and preview["task_text_blanked"] == 1
    assert store.get_task("ancient") is not None and checkpoints.deleted == []  # nothing changed

    counts = apply(store, RetentionPolicy(), NOW, checkpointer=checkpoints)
    assert counts == {
        "task_text_blanked": 1, "evidence_deleted": 1, "reviews_deleted": 0,
        "tasks_deleted": 1, "audit_deleted": 0, "usage_deleted": 1,
        "checkpoint_threads_deleted": 1,
    }  # fmt: skip
    assert store.get_task("fresh")["question"].startswith("How much")
    older = store.get_task("older")
    assert older["question"] == BLANKED and older["answer"] is None and older["status"]
    assert store.get_task("ancient") is None and store.evidence_for("ancient") == []
    assert checkpoints.deleted == ["u/t-old"]
    assert store.get_proposal("PRO-1") is not None  # a business record stays
    with store.engine.connect() as connection:
        assert len(connection.execute(select(user_daily_usage)).all()) == 1
    (run,) = store.audit_for("retention")
    assert (
        run["event_type"] == "retention_applied" and run["detail"]["counts"]["tasks_deleted"] == 1
    )
    assert apply(store, RetentionPolicy(), NOW)["task_text_blanked"] == 0  # idempotent


def test_policy_from_the_environment():
    assert RetentionPolicy.from_env({}) == RetentionPolicy()
    custom = RetentionPolicy.from_env({"FINOPS_TASK_RETENTION_DAYS": "30",
                                       "FINOPS_CONTENT_RETENTION_DAYS": "7"})  # fmt: skip
    assert (custom.task_days, custom.content_days) == (30, 7)
    with pytest.raises(ValueError):
        RetentionPolicy.from_env({"FINOPS_TASK_RETENTION_DAYS": "30",
                                  "FINOPS_CONTENT_RETENTION_DAYS": "60"})  # fmt: skip


@pytest.mark.skipif(not os.environ.get("FINOPS_TEST_POSTGRES_URL"), reason="no Postgres")
def test_concurrent_writers_on_postgres_keep_one_chain():
    import uuid

    import psycopg

    url = os.environ["FINOPS_TEST_POSTGRES_URL"]
    schema = f"a_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    try:
        scoped = f"{url}?options=-csearch_path%3D{schema}"
        Store(create_store_engine(scoped))
        workers = [Store(create_store_engine(scoped)) for _ in range(4)]
        threads = [threading.Thread(target=events, args=(w, 25, f"w{i}-"))
                   for i, w in enumerate(workers)]  # fmt: skip
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        result = verify(workers[0].engine)
        assert result["ok"] and result["checked"] == 100
        for worker in workers:
            worker.engine.dispose()
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
