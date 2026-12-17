"""The daily summary job: what it sends to the model, what it accepts back, and when it runs."""

from datetime import UTC, date, datetime, timedelta

from langgraph.store.memory import InMemoryStore

from finops_agent.agents.reasoner import ModelRouter
from finops_agent.agents.scripted import ScriptedReasoner
from finops_agent.memory import Preferences, UserMemory, contains_amount
from finops_agent.memory.summarise import run_daily_summary
from finops_agent.persistence.store import Store

NOW = datetime(2026, 6, 21, 2, 15, tzinfo=UTC)


class Recorder(ScriptedReasoner):
    """A scripted model that keeps the payloads it was given."""

    def __init__(self) -> None:
        super().__init__("scripted-haiku")
        self.payloads: list[dict] = []

    def complete(self, task, payload):
        self.payloads.append(payload)
        return super().complete(task, payload)


def router_with(haiku: ScriptedReasoner) -> ModelRouter:
    return ModelRouter({"haiku": haiku, "sonnet": ScriptedReasoner("scripted-sonnet")})


def ask(store: Store, user: str, question: str, intent: str, project: str | None, when: datetime):
    """Record a question as the workflow does, stamped at ``when``."""
    request_id = f"req-{abs(hash((user, question, when))):x}"
    store.save_task(
        request_id=request_id,
        thread_id="t-1",
        user_id=user,
        status="completed",
        question=question,
        intent=intent,
        answer="The answer said SGD 84,000.00.",
        project_id=project,
    )
    from finops_agent.persistence.store import tasks

    stamp = when.astimezone(UTC).isoformat(timespec="milliseconds")
    with store.engine.begin() as connection:
        connection.execute(
            tasks.update().where(tasks.c.request_id == request_id).values(created_at=stamp)
        )


def clock():
    return NOW


def remembered_text(memory: UserMemory, user: str) -> list[str]:
    """Every free-text value in the user's memory (ids, dates and versions are not text)."""
    saved = memory.frequent_topics(user)
    return [topic.topic for topic in saved.topics] if saved else []


def test_topics_come_from_the_questions_and_carry_no_amount_or_answer():
    store, memory, haiku = Store(), UserMemory(InMemoryStore()), Recorder()
    for days in (30, 9, 2):
        ask(store, "mei.wong", "Why did PRJ-0101 go up to SGD 86,000.00 last month?",
            "cost_change", "PRJ-0101", NOW - timedelta(days=days))  # fmt: skip
    ask(store, "mei.wong", "How much did PRJ-0118 cost in May? My key is AKIAABCDEFGHIJKLMNOP",
        "simple_lookup", "PRJ-0118", NOW - timedelta(days=5))  # fmt: skip

    report = run_daily_summary(store, memory, router_with(haiku), clock)

    assert report.as_dict() == {
        "summarised": 1, "skipped_nothing_new": 0, "rejected": 0, "pruned": 0, "model_calls": 1,
    }  # fmt: skip
    saved = memory.frequent_topics("mei.wong")
    assert [(t.topic, t.project_id, t.last_asked_at) for t in saved.topics] == [
        ("month-over-month change", "PRJ-0101", date(2026, 6, 19)),
        ("monthly cost lookup", "PRJ-0118", date(2026, 6, 16)),
    ]
    assert saved.summarised_until == NOW and saved.model_id == "scripted-haiku"
    # What the model was shown: redacted questions with the amount blanked, no answers.
    (payload,) = haiku.payloads
    sent = str(payload)
    assert "86,000" not in sent and "84,000" not in sent and "AKIA" not in sent
    assert "[amount]" in sent and "answer" not in sent
    assert remembered_text(memory, "mei.wong")
    assert not any(contains_amount(text) for text in remembered_text(memory, "mei.wong"))


def test_a_user_with_nothing_new_is_skipped_without_a_model_call():
    store, memory, haiku = Store(), UserMemory(InMemoryStore()), Recorder()
    ask(store, "mei.wong", "Why did PRJ-0101 go up?", "cost_change", "PRJ-0101",
        NOW - timedelta(days=3))  # fmt: skip
    run_daily_summary(store, memory, router_with(haiku), clock)

    later = NOW + timedelta(days=1)
    report = run_daily_summary(store, memory, router_with(haiku), lambda: later)
    assert report.skipped_nothing_new == ["mei.wong"] and report.model_calls == 0
    assert len(haiku.payloads) == 1

    ask(store, "mei.wong", "How can we save on PRJ-0101?", "optimization", "PRJ-0101",
        later + timedelta(hours=1))  # fmt: skip
    report = run_daily_summary(store, memory, router_with(haiku), lambda: later + timedelta(days=1))
    assert report.summarised == ["mei.wong"] and len(haiku.payloads) == 2
    # The second summary re-reads the whole window, not only the new question.
    assert len(haiku.payloads[1]["questions"]) == 2


def test_a_summary_with_an_amount_is_discarded_and_rewritten_once():
    store, memory, haiku = Store(), UserMemory(InMemoryStore()), Recorder()
    ask(store, "mei.wong", "Why did PRJ-0101 go up?", "cost_change", "PRJ-0101",
        NOW - timedelta(days=3))  # fmt: skip
    haiku.queue_fault("summarise_topics", "includes_amount")

    report = run_daily_summary(store, memory, router_with(haiku), clock)

    assert report.summarised == ["mei.wong"] and report.model_calls == 2
    assert "violations" in haiku.payloads[1]
    assert remembered_text(memory, "mei.wong") == ["month-over-month change"]


def test_two_summaries_with_amounts_keep_the_previous_memory_unchanged():
    store, memory, haiku = Store(), UserMemory(InMemoryStore()), Recorder()
    ask(store, "mei.wong", "Why did PRJ-0101 go up?", "cost_change", "PRJ-0101",
        NOW - timedelta(days=3))  # fmt: skip
    run_daily_summary(store, memory, router_with(haiku), clock)
    before = memory.view("mei.wong")

    ask(store, "mei.wong", "And PRJ-0118?", "simple_lookup", "PRJ-0118", NOW + timedelta(hours=2))
    haiku.queue_fault("summarise_topics", "includes_amount")
    haiku.queue_fault("summarise_topics", "includes_amount")
    report = run_daily_summary(store, memory, router_with(haiku), lambda: NOW + timedelta(days=1))

    assert report.rejected == ["mei.wong"] and report.summarised == []
    assert memory.view("mei.wong") == before


def test_a_project_the_user_never_asked_about_cannot_enter_their_topics():
    store, memory, haiku = Store(), UserMemory(InMemoryStore()), Recorder()
    ask(store, "mei.wong", "Why did PRJ-0101 go up?", "cost_change", "PRJ-0101",
        NOW - timedelta(days=3))  # fmt: skip
    haiku.queue_fault("summarise_topics", "unknown_project")
    run_daily_summary(store, memory, router_with(haiku), clock)
    assert memory.frequent_topics("mei.wong").topics == []
    assert memory.suggested_projects("mei.wong") == []


def test_only_the_last_90_days_count_and_each_user_is_summarised_alone():
    store, memory, haiku = Store(), UserMemory(InMemoryStore()), Recorder()
    ask(store, "mei.wong", "Why did PRJ-0101 go up?", "cost_change", "PRJ-0101",
        NOW - timedelta(days=120))  # fmt: skip
    ask(store, "mei.wong", "How much did PRJ-0118 cost?", "simple_lookup", "PRJ-0118",
        NOW - timedelta(days=10))  # fmt: skip
    ask(store, "omar.lim", "How much did PRJ-0102 cost?", "simple_lookup", "PRJ-0102",
        NOW - timedelta(days=1))  # fmt: skip

    report = run_daily_summary(store, memory, router_with(haiku), clock)

    assert report.summarised == ["mei.wong", "omar.lim"]
    assert [t.project_id for t in memory.frequent_topics("mei.wong").topics] == ["PRJ-0118"]
    assert [t.project_id for t in memory.frequent_topics("omar.lim").topics] == ["PRJ-0102"]
    by_user = {str(p["questions"]): p for p in haiku.payloads}
    assert all("PRJ-0102" not in text or "PRJ-0118" not in text for text in by_user)


def test_at_most_five_topics_are_kept_and_old_ones_are_pruned_when_the_user_goes_quiet():
    store, memory, haiku = Store(), UserMemory(InMemoryStore()), Recorder()
    for n in range(8):
        ask(store, "ravi.kumar", f"How much did PRJ-02{n:02d} cost?", "simple_lookup",
            f"PRJ-02{n:02d}", NOW - timedelta(days=n + 1))  # fmt: skip
    run_daily_summary(store, memory, router_with(haiku), clock)
    assert len(memory.frequent_topics("ravi.kumar").topics) == 5

    memory.set_preferences("ravi.kumar", Preferences(default_cost_basis="billed_cost"))
    much_later = NOW + timedelta(days=200)
    report = run_daily_summary(
        store, memory, router_with(haiku), lambda: much_later, known_users=memory.users()
    )
    assert report.pruned == ["ravi.kumar"] and report.model_calls == 0
    assert memory.frequent_topics("ravi.kumar").topics == []
    # Preferences are the user's own setting: the job never touches them.
    assert memory.preferences("ravi.kumar").default_cost_basis == "billed_cost"
