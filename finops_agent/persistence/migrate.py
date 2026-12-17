"""Brings the business tables to the current schema with Alembic.

    python -m finops_agent.persistence.migrate            # upgrade FINOPS_STORE_URL
    python -m finops_agent.persistence.migrate --check    # exit 1 if not current

``Store`` runs ``upgrade`` when it opens a database, so a new release migrates
itself on start-up. Several workers starting at once are safe on Postgres: the
upgrade runs under an advisory lock. A database made before migrations existed
(tables, but no ``alembic_version``) is recognised as revision 0001 first.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
BASELINE = "0001"
_LOCK_KEY = 0x46494E4F5053  # "FINOPS"


def _config(connection: Connection) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.attributes["connection"] = connection
    return config


def head() -> str:
    script = ScriptDirectory(str(MIGRATIONS))
    return str(script.get_current_head())


def current(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def upgrade(engine: Engine, revision: str = "head") -> None:
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})
        config = _config(connection)
        tables = set(inspect(connection).get_table_names())
        if "alembic_version" not in tables and "tasks" in tables:
            command.stamp(config, BASELINE)
        command.upgrade(config, revision)


def main(argv: list[str] | None = None) -> int:
    from finops_agent.persistence.store import create_store_engine

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if not at the latest")
    options = parser.parse_args(argv)
    engine = create_store_engine(os.environ.get("FINOPS_STORE_URL") or "build/finops.db")
    if options.check:
        found = current(engine)
        print(f"database at {found}, latest {head()}")
        return 0 if found == head() else 1
    upgrade(engine)
    print(f"database at {current(engine)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
