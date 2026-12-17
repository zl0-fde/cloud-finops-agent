"""The memory records themselves: shape, the no-amount rule, and one user per namespace."""

import sqlite3
from datetime import UTC, date, datetime

import pytest
from langgraph.store.memory import InMemoryStore
from langgraph.store.sqlite import SqliteStore
from pydantic import ValidationError
from sqlalchemy import text

from finops_agent.memory import FrequentTopics, Preferences, Topic, UserMemory, contains_amount
from finops_agent.memory.migrate import migrate_user_settings
from finops_agent.persistence.store import Store, create_store_engine

NOW = datetime(2026, 6, 21, tzinfo=UTC)


def topics(*items: Topic) -> FrequentTopics:
    return FrequentTopics(
        topics=list(items), summarised_until=NOW, model_id="scripted-haiku", prompt_version="1"
    )


def test_preferences_round_trip_and_an_empty_one_removes_the_record():
    store = InMemoryStore()
    memory = UserMemory(store)
    assert memory.preferences("fiona.tan") == Preferences()

    memory.set_preferences(
        "fiona.tan",
        Preferences(default_project_id="PRJ-0104", default_cost_basis="effective_cost"),
    )
    assert memory.preferences("fiona.tan").default_project_id == "PRJ-0104"
    # The record is stored as in the specification: two fields, nothing else.
    (namespace,) = store.list_namespaces(prefix=("user_memory",))
    assert store.get(namespace, "preferences").value == {
        "default_project_id": "PRJ-0104",
        "default_cost_basis": "effective_cost",
    }

    memory.set_preferences("fiona.tan", Preferences())
    assert store.get(namespace, "preferences") is None


def test_a_user_id_with_a_period_or_an_at_sign_gets_its_own_namespace():
    memory = UserMemory(InMemoryStore())
    for user in ("fiona.tan", "fiona_tan", "fiona.tan@example.test", "fiona%2Etan"):
        memory.set_preferences(user, Preferences(default_project_id=f"PRJ-{len(user):04d}"))
    assert memory.users() == sorted(
        ["fiona.tan", "fiona_tan", "fiona.tan@example.test", "fiona%2Etan"]
    )
    assert memory.preferences("fiona.tan").default_project_id == "PRJ-0009"
    assert memory.preferences("fiona_tan").default_project_id == "PRJ-0009"
    assert memory.preferences("fiona%2Etan").default_project_id == "PRJ-0011"
    with pytest.raises(ValueError):
        memory.preferences("  ")


def test_one_users_memory_is_never_returned_for_another_user():
    memory = UserMemory(InMemoryStore())
    memory.set_preferences("user-a", Preferences(default_project_id="PRJ-0101"))
    memory.set_frequent_topics(
        "user-a", topics(Topic(topic="month-over-month increase", project_id="PRJ-0101",
                               last_asked_at=date(2026, 6, 20)))
    )  # fmt: skip
    assert memory.view("user-b") == {
        "preferences": {"default_project_id": None, "default_cost_basis": None},
        "frequent_topics": None,
    }
    assert memory.suggested_projects("user-b") == []
    memory.forget("user-b")  # deleting B's (empty) memory leaves A's alone
    assert memory.suggested_projects("user-a")[0]["project_id"] == "PRJ-0101"


@pytest.mark.parametrize(
    "text",
    [
        "why spend passed SGD 84,000.00",
        "the $1200 invoice",
        "budget of 2.5 million",
        "overrun of 12,450",
        "cost 117000.00 in July",
        "about 40k a month",
        "USD 99",
    ],
)
def test_text_with_an_amount_is_recognised_and_refused_as_a_topic(text):
    assert contains_amount(text)
    with pytest.raises(ValidationError):
        Topic(topic=text, last_asked_at=date(2026, 6, 20))


@pytest.mark.parametrize(
    "text",
    [
        "month-over-month increase",
        "top 5 services by cost",
        "costs for 2026-05",
        "last 3 months of EC2 spend",
        "PRJ-0104 rightsizing options",
        "policy POL-FIN-003 version 2.0",
    ],
)
def test_ordinary_topics_are_not_mistaken_for_amounts(text):
    assert not contains_amount(text)
    assert Topic(topic=text, last_asked_at=date(2026, 6, 20)).topic == text


def test_topics_are_capped_and_suggestions_put_the_default_project_first():
    memory = UserMemory(InMemoryStore())
    with pytest.raises(ValidationError):
        topics(
            *[Topic(topic=f"topic number {n}", last_asked_at=date(2026, 6, 1)) for n in range(6)]
        )
    memory.set_preferences("u", Preferences(default_project_id="PRJ-0300"))
    memory.set_frequent_topics(
        "u",
        topics(
            Topic(topic="older topic", project_id="PRJ-0100", last_asked_at=date(2026, 5, 1)),
            Topic(topic="newer topic", project_id="PRJ-0200", last_asked_at=date(2026, 6, 1)),
            Topic(topic="default again", project_id="PRJ-0300", last_asked_at=date(2026, 6, 2)),
            Topic(topic="no project", last_asked_at=date(2026, 6, 3)),
        ),
    )
    assert [item["project_id"] for item in memory.suggested_projects("u")] == [
        "PRJ-0300",
        "PRJ-0200",
        "PRJ-0100",
    ]


def test_memory_in_a_sqlite_file_survives_a_restart_and_has_no_vector_index(tmp_path):
    path = tmp_path / "memory.sqlite"

    def open_store():
        connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        store = SqliteStore(connection)
        store.setup()
        return connection, store

    connection, store = open_store()
    UserMemory(store).set_preferences("u-1", Preferences(default_cost_basis="billed_cost"))
    assert store.index_config is None  # no embeddings are ever made from memory
    connection.close()

    connection, store = open_store()
    assert UserMemory(store).preferences("u-1").default_cost_basis == "billed_cost"
    connection.close()


def test_the_old_default_cost_basis_table_is_moved_into_memory_once(tmp_path):
    from finops_agent.persistence.migrate import upgrade

    engine = create_store_engine(tmp_path / "old.db")
    upgrade(engine, "0001")  # a database as the first release left it
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO user_settings VALUES ('u-1', 'billed_cost'), "
                "('u-2', 'effective_cost'), ('u-3', NULL), ('u-4', 'not_a_basis')"
            )
        )
    Store(engine)  # upgraded to the current schema; user_settings is still there
    memory = UserMemory(InMemoryStore())
    # A preference the user set since then is not overwritten by the old row.
    memory.set_preferences("u-2", Preferences(default_cost_basis="list_cost"))

    assert migrate_user_settings(engine, memory) == 1
    assert memory.preferences("u-1").default_cost_basis == "billed_cost"
    assert memory.preferences("u-2").default_cost_basis == "list_cost"
    assert memory.preferences("u-3") == Preferences() == memory.preferences("u-4")
    assert migrate_user_settings(engine, memory) == 0  # the table is gone: nothing to do
