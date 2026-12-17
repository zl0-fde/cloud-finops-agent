"""The schema is owned by the migrations; they must build exactly what the code declares."""

import os

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, text

from finops_agent.persistence import migrate
from finops_agent.persistence.store import Store, create_store_engine, metadata


def differences(engine):
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        return [
            change
            for change in compare_metadata(context, metadata)
            # user_settings is dropped by the memory migration after its rows move.
            if not (change[0] == "remove_table" and change[1].name == "user_settings")
        ]


def test_a_new_database_is_built_by_the_migrations_and_matches_the_tables(tmp_path):
    engine = create_store_engine(tmp_path / "new.db")
    Store(engine)
    assert migrate.current(engine) == migrate.head()
    assert differences(engine) == []


def test_a_database_from_before_migrations_is_recognised_and_upgraded(tmp_path):
    engine = create_store_engine(tmp_path / "old.db")
    with engine.begin() as connection:
        # What the first release created with create_all: tables, no alembic_version.
        connection.execute(
            text(
                "CREATE TABLE tasks (request_id VARCHAR(64) PRIMARY KEY, thread_id VARCHAR(64) "
                "NOT NULL, user_id VARCHAR(128) NOT NULL, status VARCHAR(32) NOT NULL, "
                "intent VARCHAR(32), question TEXT NOT NULL, answer TEXT, versions TEXT NOT "
                "NULL, created_at VARCHAR(40) NOT NULL, updated_at VARCHAR(40) NOT NULL)"
            )
        )
        connection.execute(text("INSERT INTO tasks VALUES ('r', 't', 'u', 's', NULL, 'q', "
                                "NULL, '{}', 'c', 'u')"))  # fmt: skip
    Store(engine)
    assert migrate.current(engine) == migrate.head()
    assert "project_id" in {c["name"] for c in inspect(engine).get_columns("tasks")}
    assert Store(engine).get_task("r")["question"] == "q"  # the data is kept


def test_upgrading_twice_and_the_check_command(tmp_path, monkeypatch, capsys):
    path = tmp_path / "x.db"
    monkeypatch.setenv("FINOPS_STORE_URL", str(path))
    engine = create_store_engine(path)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE unrelated (id INTEGER)"))
    assert migrate.main(["--check"]) == 1
    assert migrate.main([]) == 0
    assert migrate.main([]) == 0  # nothing left to do
    assert migrate.main(["--check"]) == 0
    assert f"database at {migrate.head()}" in capsys.readouterr().out


def test_the_downgrade_of_this_release_works(tmp_path):
    from alembic import command

    engine = create_store_engine(tmp_path / "down.db")
    Store(engine)
    with engine.begin() as connection:
        command.downgrade(migrate._config(connection), "0001")
    assert {"chart_reviews", "quality_reviews"}.isdisjoint(inspect(engine).get_table_names())
    migrate.upgrade(engine)
    assert differences(engine) == []


@pytest.mark.skipif(not os.environ.get("FINOPS_TEST_POSTGRES_URL"), reason="no Postgres")
def test_migrations_on_postgres_match_the_tables_too():
    import uuid

    import psycopg

    url = os.environ["FINOPS_TEST_POSTGRES_URL"]
    schema = f"m_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    try:
        engine = create_store_engine(f"{url}?options=-csearch_path%3D{schema}")
        Store(engine)
        Store(engine)  # a second worker starting: the advisory lock serialises them
        assert migrate.current(engine) == migrate.head() and differences(engine) == []
        engine.dispose()
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
