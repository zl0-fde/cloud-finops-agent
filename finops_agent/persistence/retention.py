"""How long records are kept, and the daily job that enforces it.

    python -m finops_agent.persistence.retention           # from cron, daily
    python -m finops_agent.persistence.retention --dry-run # what would go

- The question and answer text of a task: 180 days, then blanked
  (``FINOPS_CONTENT_RETENTION_DAYS``).
- Tasks, their evidence references, quality reviews and paused conversations
  (checkpoints): 400 days (``FINOPS_TASK_RETENTION_DAYS``).
- Audit events: 2,555 days, 7 years (``FINOPS_AUDIT_RETENTION_DAYS``).
- Daily usage counters: 90 days (``FINOPS_USAGE_RETENTION_DAYS``).
- Proposals, tickets and savings measurements are business records and are kept.
- Long-term memory: topics older than 90 days are pruned by the daily summary.

Blanking the text first keeps a task's ids, status, intent, versions and audit
trail (what happened and with which versions) long after the words of the
question are gone. Each run writes one audit event with its counts. Set the
periods to your organisation's retention policy before going live.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update

from finops_agent.persistence.store import (
    Store,
    audit_events,
    evidence_refs,
    quality_reviews,
    tasks,
    user_daily_usage,
)

BLANKED = "[removed after the retention period]"


@dataclass(frozen=True)
class RetentionPolicy:
    content_days: int = 180
    task_days: int = 400
    audit_days: int = 2555
    usage_days: int = 90

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RetentionPolicy:
        env = os.environ if env is None else env

        def days(name: str, default: int) -> int:
            raw = (env.get(name) or "").strip()
            return max(1, int(raw)) if raw else default

        policy = cls(
            content_days=days("FINOPS_CONTENT_RETENTION_DAYS", cls.content_days),
            task_days=days("FINOPS_TASK_RETENTION_DAYS", cls.task_days),
            audit_days=days("FINOPS_AUDIT_RETENTION_DAYS", cls.audit_days),
            usage_days=days("FINOPS_USAGE_RETENTION_DAYS", cls.usage_days),
        )
        if policy.content_days > policy.task_days:
            raise ValueError("Question text cannot be kept longer than its task")
        return policy


def _cutoff(now: datetime, days: int) -> str:
    return (now - timedelta(days=days)).astimezone(UTC).isoformat(timespec="milliseconds")


def apply(
    store: Store,
    policy: RetentionPolicy,
    now: datetime,
    *,
    checkpointer: Any = None,
    dry_run: bool = False,
) -> dict[str, int]:
    content_cut = _cutoff(now, policy.content_days)
    task_cut = _cutoff(now, policy.task_days)
    audit_cut = _cutoff(now, policy.audit_days)
    usage_cut = (now - timedelta(days=policy.usage_days)).date().isoformat()
    counts: dict[str, int] = {}
    with store.engine.begin() as connection:
        old = connection.execute(
            select(tasks.c.request_id, tasks.c.thread_id, tasks.c.user_id).where(
                tasks.c.created_at < task_cut
            )
        ).all()
        old_ids = [row.request_id for row in old]
        threads = sorted({f"{row.user_id}/{row.thread_id}" for row in old})
        blank = (
            update(tasks)
            .where(tasks.c.created_at < content_cut, tasks.c.created_at >= task_cut,
                   tasks.c.question != BLANKED)
            .values(question=BLANKED, answer=None)
        )  # fmt: skip
        statements = {
            "task_text_blanked": blank,
            "evidence_deleted": delete(evidence_refs).where(
                evidence_refs.c.request_id.in_(old_ids)
            ),
            "reviews_deleted": delete(quality_reviews).where(
                quality_reviews.c.request_id.in_(old_ids)
            ),
            "tasks_deleted": delete(tasks).where(tasks.c.request_id.in_(old_ids)),
            "audit_deleted": delete(audit_events).where(audit_events.c.occurred_at < audit_cut),
            "usage_deleted": delete(user_daily_usage).where(user_daily_usage.c.day < usage_cut),
        }
        for name, statement in statements.items():
            if dry_run:
                counts[name] = _would(connection, statement)
            else:
                counts[name] = int(connection.execute(statement).rowcount or 0)
    counts["checkpoint_threads_deleted"] = 0
    if checkpointer is not None and not dry_run:
        for thread in threads:
            checkpointer.delete_thread(thread)
        counts["checkpoint_threads_deleted"] = len(threads)
    elif dry_run:
        counts["checkpoint_threads_deleted"] = len(threads)
    if not dry_run:
        store.audit("retention", "system", "retention", "retention_applied",
                    {"counts": counts, "policy": policy.__dict__})  # fmt: skip
    return counts


def _would(connection: Any, statement: Any) -> int:
    """The number of rows a statement would touch (dry run): run it in a savepoint
    and roll that back, so nothing changes."""
    nested = connection.begin_nested()
    try:
        return int(connection.execute(statement).rowcount or 0)
    finally:
        nested.rollback()


def main(argv: list[str] | None = None) -> int:
    from finops_agent.api.serve import ServeSettings
    from finops_agent.persistence.backends import open_persistence

    parser = argparse.ArgumentParser(description="Apply the retention policy")
    parser.add_argument("--dry-run", action="store_true")
    options = parser.parse_args(argv)
    settings = ServeSettings.from_env()
    with open_persistence(
        settings.store_url, checkpoint_url=settings.checkpoint_url, memory_url=settings.memory_url
    ) as persistence:
        counts = apply(
            persistence.store,
            RetentionPolicy.from_env(),
            datetime.now(UTC),
            checkpointer=persistence.checkpointer,
            dry_run=options.dry_run,
        )
    print(json.dumps({"dry_run": options.dry_run, **counts}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
