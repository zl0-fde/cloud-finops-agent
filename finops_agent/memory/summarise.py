"""The daily summary of what each user keeps asking about.

    python -m finops_agent.memory            # run from cron once a day

For every user who asked something since their last summary, the small model
reads their questions of the last 90 days and names up to five topics. Users
with nothing new are skipped without a model call.

What the code guarantees, whatever the model writes:

- The model sees redacted questions with amounts blanked out, never an answer.
- A summary that contains an amount is discarded and asked for again once; if
  the second one does too, the user's previous memory is kept unchanged.
- A topic can only name a project the user actually asked about; the date it
  was last asked is computed here, not taken from the model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from finops_agent.agents.prompts import PROMPT_VERSION
from finops_agent.agents.reasoner import ModelRouter, structured_call
from finops_agent.checks.guardrails import redact_sensitive
from finops_agent.clock import Clock
from finops_agent.memory.user_memory import (
    _AMOUNT,
    MAX_TOPICS,
    FrequentTopics,
    Topic,
    UserMemory,
    contains_amount,
)

WINDOW_DAYS = 90
NODE = "memory_summary"
TASK = "summarise_topics"


class TopicDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=3, max_length=80)
    project_id: str | None = Field(default=None, max_length=64)


class TopicSummary(BaseModel):
    """What the model returns: topics only. Dates and bookkeeping are added by code."""

    model_config = ConfigDict(extra="forbid")

    topics: list[TopicDraft] = Field(default_factory=list, max_length=MAX_TOPICS)


class QuestionSource:
    """Where the questions come from: ``Store.questions_since`` in practice."""

    def questions_since(
        self, since: str, until: str | None = None
    ) -> dict[str, list[dict[str, Any]]]:  # pragma: no cover - protocol
        raise NotImplementedError


@dataclass
class SummaryReport:
    summarised: list[str] = field(default_factory=list)
    skipped_nothing_new: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)  # previous memory kept
    pruned: list[str] = field(default_factory=list)  # topics older than the window removed
    model_calls: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "summarised": len(self.summarised),
            "skipped_nothing_new": len(self.skipped_nothing_new),
            "rejected": len(self.rejected),
            "pruned": len(self.pruned),
            "model_calls": self.model_calls,
        }


def _timestamp(moment: datetime) -> str:
    """The format ``Store`` writes ``created_at`` in, so text comparison is date order."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


def _asked_on(question: dict[str, Any]) -> date:
    return datetime.fromisoformat(question["asked_at"]).date()


def _for_model(question: dict[str, Any]) -> dict[str, Any]:
    text = redact_sensitive(question["question"]).text
    return {
        "question": _AMOUNT.sub("[amount]", text),
        "intent": question.get("intent"),
        "project_id": question.get("project_id"),
        "asked_on": _asked_on(question).isoformat(),
    }


def _topics_from(summary: TopicSummary, questions: list[dict[str, Any]]) -> list[Topic]:
    """Keep what the questions support and date each topic from them."""
    latest_by_project: dict[str | None, date] = {}
    for question in questions:
        project = question.get("project_id")
        asked = _asked_on(question)
        if asked > latest_by_project.get(project, date.min):
            latest_by_project[project] = asked
    latest = max(latest_by_project.values())
    topics: list[Topic] = []
    seen: set[tuple[str, str | None]] = set()
    for draft in summary.topics:
        if draft.project_id is not None and draft.project_id not in latest_by_project:
            continue  # a project this user never asked about: not from their questions
        key = (draft.topic.strip().lower(), draft.project_id)
        if key in seen:
            continue
        seen.add(key)
        topics.append(
            Topic(
                topic=draft.topic,
                project_id=draft.project_id,
                last_asked_at=latest_by_project.get(draft.project_id, latest),
            )
        )
    return topics[:MAX_TOPICS]


def summarise_user(
    memory: UserMemory,
    router: ModelRouter,
    user_id: str,
    questions: list[dict[str, Any]],
    now: datetime,
) -> tuple[str, int]:
    """Summarise one user's questions. Returns ("summarised" | "rejected", model calls)."""
    payload: dict[str, Any] = {
        "questions": [_for_model(question) for question in questions],
        "max_topics": MAX_TOPICS,
    }
    calls = 0
    for _ in range(2):
        summary, records = structured_call(router, NODE, TASK, payload, TopicSummary)
        calls += len(records)
        if summary is None:
            return "rejected", calls
        if any(contains_amount(draft.topic) for draft in summary.topics):
            # Dropped whole, then asked for again once, saying why.
            payload = {**payload, "violations": ["A topic contained an amount. Never state one."]}
            continue
        memory.set_frequent_topics(
            user_id,
            FrequentTopics(
                topics=_topics_from(summary, questions),
                summarised_until=now,
                model_id=router.for_node(NODE).model_id,
                prompt_version=PROMPT_VERSION,
            ),
        )
        return "summarised", calls
    return "rejected", calls


def run_daily_summary(
    source: QuestionSource,
    memory: UserMemory,
    router: ModelRouter,
    clock: Clock,
    *,
    window_days: int = WINDOW_DAYS,
    known_users: list[str] | None = None,
) -> SummaryReport:
    """Summarise every user with new questions; prune topics that fell out of the window.

    ``known_users`` are users who may have memory but no question in the window
    (their old topics are pruned); pass the ids found in the memory store.
    """
    now = clock().astimezone(UTC)
    window_start = now - timedelta(days=window_days)
    by_user = source.questions_since(_timestamp(window_start), _timestamp(now))
    report = SummaryReport()
    for user_id in sorted(by_user):
        questions = by_user[user_id]
        current = memory.frequent_topics(user_id)
        if current is not None:
            marker = _timestamp(current.summarised_until)
            if not any(question["asked_at"] >= marker for question in questions):
                report.skipped_nothing_new.append(user_id)
                continue
        outcome, calls = summarise_user(memory, router, user_id, questions, now)
        report.model_calls += calls
        (report.summarised if outcome == "summarised" else report.rejected).append(user_id)
    for user_id in sorted(set(known_users or []) - set(by_user)):
        current = memory.frequent_topics(user_id)
        if current is None:
            continue
        kept = [topic for topic in current.topics if topic.last_asked_at >= window_start.date()]
        if len(kept) != len(current.topics):
            memory.set_frequent_topics(user_id, current.model_copy(update={"topics": kept}))
            report.pruned.append(user_id)
    return report
