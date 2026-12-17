"""The four acceptance checks for long-term memory, end to end on the local stack.

1. In a new session a vague question gets the user's usual project offered, and
   nothing is queried for it until the user confirms.
2. User A's memory never shows up in user B's session.
3. Once access to a project is withdrawn, it is no longer offered.
4. Memory holds no amount.
"""

import pytest

from finops_agent.clock import system_clock
from finops_agent.identity.seed import (
    CLOUD_ENGINEER,
    DEPARTMENT_MANAGER,
    PROJECT_OWNER,
)
from finops_agent.memory import Preferences, contains_amount
from finops_agent.memory.summarise import run_daily_summary
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import COST_BASIS, CREDIT

VAGUE = "Why is it up again?"
CREDIT_QUESTION = f"Why was {CREDIT.project_name} cheaper in May than in April?"


@pytest.fixture
def runtime(gold_path):
    with build_local_runtime(gold_path, as_of=CREDIT.as_of) as local:
        yield local


def summarise(runtime):
    # Questions are stamped with the real time, so the job runs on the real clock.
    return run_daily_summary(runtime.store, runtime.memory, runtime.router, system_clock)


def tools(response) -> list[tuple[str, str]]:
    return [(call["tool"], call["requested_by"]) for call in response.tool_calls]


def learn_the_usual_project(runtime, user=DEPARTMENT_MANAGER):
    """Two sessions about the same project, then the nightly summary."""
    for _ in range(2):
        asked = runtime.service.ask(runtime.token_for(user), CREDIT_QUESTION)
        assert asked.outcome == "answered"
    assert summarise(runtime).summarised == [user.user_id]


# ------------------------------------------------- 1. suggest, then wait


def test_a_vague_question_in_a_new_session_offers_the_usual_project_and_waits(runtime):
    learn_the_usual_project(runtime)
    token = runtime.token_for(DEPARTMENT_MANAGER)

    waiting = runtime.service.ask(token, VAGUE)  # a new thread: nothing confirmed in it

    assert waiting.status == "waiting_for_input" and waiting.answer is None
    assert waiting.clarification["source"] == "memory"
    assert waiting.clarification["question"].startswith(
        f"You often ask about {CREDIT.project_id} ({CREDIT.project_name})."
    )
    assert [item["project_id"] for item in waiting.clarification["candidates"]] == [
        CREDIT.project_id
    ]
    assert "memory_suggestion" in waiting.flags
    # Only the visibility check ran. No cost was queried for a project nobody confirmed.
    assert tools(waiting) == [("resolve_project", "memory")]
    assert waiting.facts == [] and waiting.query_ids == []

    confirmed = runtime.service.reply(token, waiting.thread_id, "yes")
    # The project is settled; the month still is not, so that is asked next.
    assert confirmed.status == "waiting_for_input"
    assert confirmed.clarification["field"] == "period"
    assert confirmed.params["project_id"] == CREDIT.project_id

    answered = runtime.service.reply(token, waiting.thread_id, "May 2026")
    assert (answered.status, answered.outcome) == ("completed", "answered")
    assert answered.params["project_id"] == CREDIT.project_id
    assert ("compare_periods", "model") in tools(answered)
    events = [e["event_type"] for e in runtime.service.task(token, answered.request_id)["audit"]]
    assert "memory_suggested" in events


def test_a_project_the_user_names_wins_over_the_remembered_one(runtime):
    runtime.memory.set_preferences(
        CLOUD_ENGINEER.user_id, Preferences(default_project_id=CREDIT.project_id)
    )
    token = runtime.token_for(CLOUD_ENGINEER)

    # Named in the question: memory is not consulted at all.
    direct = runtime.service.ask(token, "Why was PRJ-0104 cheaper in May than in April?")
    assert direct.params.get("project_id") == "PRJ-0104"
    assert "memory_suggestion" not in direct.flags

    # Named in the reply to the offer: the reply wins.
    waiting = runtime.service.ask(token, VAGUE)
    assert waiting.clarification["question"].startswith("Your default project is")
    other = runtime.service.reply(token, waiting.thread_id, "no, PRJ-0104")
    assert other.params["project_id"] == "PRJ-0104"
    assert other.clarification["field"] == "period"


def test_declining_the_offer_does_not_use_the_project_and_is_not_asked_twice(runtime):
    runtime.memory.set_preferences(
        DEPARTMENT_MANAGER.user_id, Preferences(default_project_id=CREDIT.project_id)
    )
    token = runtime.token_for(DEPARTMENT_MANAGER)

    waiting = runtime.service.ask(token, VAGUE)
    declined = runtime.service.reply(token, waiting.thread_id, "no")

    assert "memory_suggestion_declined" in declined.flags
    assert declined.params.get("project_id") is None
    assert declined.clarification["field"] == "period"  # not the project offer again
    answered = runtime.service.reply(token, waiting.thread_id, "May 2026")
    assert answered.outcome == "answered" and answered.params.get("project_id") is None


def test_a_clear_question_about_the_whole_scope_is_not_interrupted_by_memory(runtime):
    runtime.memory.set_preferences(
        DEPARTMENT_MANAGER.user_id, Preferences(default_project_id=CREDIT.project_id)
    )
    response = runtime.service.ask(
        runtime.token_for(DEPARTMENT_MANAGER), "How much did we spend in May 2026?"
    )
    assert response.outcome == "answered" and "memory_suggestion" not in response.flags


def test_an_optimization_question_without_a_project_offers_the_usual_one(runtime):
    runtime.memory.set_preferences(
        CLOUD_ENGINEER.user_id, Preferences(default_project_id=CREDIT.project_id)
    )
    token = runtime.token_for(CLOUD_ENGINEER)
    waiting = runtime.service.ask(token, "How can we save money?")
    assert waiting.clarification["source"] == "memory"
    done = runtime.service.reply(token, waiting.thread_id, "yes please")
    assert done.params["project_id"] == CREDIT.project_id
    assert done.status in ("completed", "waiting_for_review")


# --------------------------------------------- 2. one user's memory only


def test_user_a_memory_never_appears_in_user_b_session(runtime):
    learn_the_usual_project(runtime)  # mei.wong
    runtime.memory.set_preferences(
        DEPARTMENT_MANAGER.user_id,
        Preferences(default_project_id=CREDIT.project_id, default_cost_basis="list_cost"),
    )

    # ravi.kumar can see the same department, so the project would pass his
    # permission check: only the namespace keeps it out of his session.
    other = runtime.service.ask(runtime.token_for(CLOUD_ENGINEER), VAGUE)
    assert other.clarification["field"] == "period"
    assert other.clarification.get("source") != "memory"
    assert "memory_suggestion" not in other.flags
    assert CREDIT.project_id not in str(other.clarification)
    assert tools(other) == []
    assert other.params["cost_basis"] != "list_cost"

    assert runtime.service.memory(runtime.token_for(CLOUD_ENGINEER)) == {
        "preferences": {"default_project_id": None, "default_cost_basis": None},
        "frequent_topics": None,
    }
    # A's memory is intact and still used for A.
    again = runtime.service.ask(runtime.token_for(DEPARTMENT_MANAGER), VAGUE)
    assert again.clarification["source"] == "memory"


# ---------------------------------------- 3. access withdrawn: not offered


def test_a_project_is_not_offered_after_access_to_it_is_withdrawn(runtime):
    learn_the_usual_project(runtime)
    token = runtime.token_for(DEPARTMENT_MANAGER)
    assert runtime.service.ask(token, VAGUE).clarification["source"] == "memory"

    # mei.wong moves to another department: the project is still in her memory.
    runtime.store.revoke("group", "grp-rgh-clinical")
    runtime.store.grant("user", DEPARTMENT_MANAGER.user_id, role="manager",
                        department_codes=("NCH-DIGI",))  # fmt: skip
    assert runtime.memory.suggested_projects(DEPARTMENT_MANAGER.user_id)

    after = runtime.service.ask(token, VAGUE)
    assert after.clarification.get("source") != "memory"
    assert after.clarification["field"] == "period"
    assert "memory_suggestion" not in after.flags
    assert "memory_suggestion_dropped" in after.flags
    # Neither the project nor its name is repeated back to her.
    assert CREDIT.project_id not in str(after.clarification)
    assert CREDIT.project_name not in str(after.clarification)


def test_a_default_project_must_be_one_the_user_can_see_when_it_is_saved(runtime):
    from finops_agent.runtime.service import PreferenceRejected

    token = runtime.token_for(PROJECT_OWNER)  # sees PRJ-0102 only
    saved = runtime.service.set_preferences(token, default_project_id=COST_BASIS.project_id)
    assert saved["preferences"]["default_project_id"] == COST_BASIS.project_id
    with pytest.raises(PreferenceRejected):
        runtime.service.set_preferences(token, default_project_id=CREDIT.project_id)
    with pytest.raises(PreferenceRejected):
        runtime.service.set_preferences(token, default_project_id="PRJ-9999")
    assert runtime.service.memory(token)["preferences"]["default_project_id"] == (
        COST_BASIS.project_id
    )


# ------------------------------------------------- 4. no amount in memory


def test_memory_holds_no_amount_after_real_answers_with_amounts(runtime):
    token = runtime.token_for(DEPARTMENT_MANAGER)
    answer = runtime.service.ask(token, CREDIT_QUESTION).answer
    assert contains_amount(answer)  # the answers do state amounts ...
    runtime.service.ask(token, f"Did {CREDIT.project_id} really cost SGD 77,000.00 in May 2026?")
    summarise(runtime)

    view = runtime.service.memory(token)
    assert view["frequent_topics"]["topics"]  # ... and something was remembered ...
    for topic in view["frequent_topics"]["topics"]:
        assert not contains_amount(topic["topic"])
        assert set(topic) == {"topic", "project_id", "last_asked_at"}
    assert set(view["preferences"]) == {"default_project_id", "default_cost_basis"}
    assert "77,000" not in str(view) and "86,000" not in str(view)


def test_a_user_can_see_and_delete_their_own_memory(runtime):
    learn_the_usual_project(runtime)
    token = runtime.token_for(DEPARTMENT_MANAGER)
    assert runtime.service.memory(token)["frequent_topics"]["topics"]

    assert runtime.service.forget(token) == {
        "preferences": {"default_project_id": None, "default_cost_basis": None},
        "frequent_topics": None,
    }
    forgotten = runtime.service.ask(token, VAGUE)
    assert forgotten.clarification.get("source") != "memory"
