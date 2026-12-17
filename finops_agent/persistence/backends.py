"""Opens the three kinds of durable state behind one call.

- Business tables (grants, tasks, evidence, audit, proposals): SQLAlchemy, on
  SQLite locally and on Postgres in the personal edition.
- LangGraph checkpoints (where a paused thread stopped): ``SqliteSaver`` locally,
  ``PostgresSaver`` in the personal edition.
- Long-term memory (a LangGraph Store with no embedding index): ``InMemoryStore``
  or ``SqliteStore`` locally, ``PostgresStore`` in the personal edition.

One PostgreSQL URL is enough: when the business tables are on Postgres, the
checkpoints and the memory go to the same database unless told otherwise. A
draft waiting for review then survives a restart of the API container, because
nothing it needs is inside the container.

The Postgres drivers are imported only when a Postgres URL is used, so tests and
the offline evaluation need neither the packages nor a server.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from finops_agent.persistence.store import Store, create_store_engine, is_postgres_url

_INSTALL_HINT = 'PostgreSQL support is not installed. Run: pip install -e ".[postgres]"'


@dataclass
class Persistence:
    store: Store
    checkpointer: Any
    memory: Any  # a langgraph BaseStore
    _closers: list[Callable[[], None]] = field(default_factory=list)

    def close(self) -> None:
        while self._closers:
            self._closers.pop()()
        self.store.engine.dispose()

    def __enter__(self) -> Persistence:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def psycopg_url(url: str) -> str:
    """The URL without a SQLAlchemy driver suffix, as psycopg expects it."""
    scheme, separator, rest = url.partition("://")
    return f"{scheme.split('+')[0]}{separator}{rest}"


def _sqlite(target: str | Path | None) -> sqlite3.Connection:
    if target is None:
        return sqlite3.connect(":memory:", check_same_thread=False)
    path = Path(str(target).removeprefix("sqlite:///"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(str(path), check_same_thread=False)


def _postgres_pool(url: str) -> Any:
    try:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
    except ImportError as exc:  # pragma: no cover - depends on the installed extras
        raise RuntimeError(_INSTALL_HINT) from exc
    # autocommit and dict rows are what the LangGraph savers require; prepared
    # statements are off so the pool also works behind a transaction pooler.
    return ConnectionPool(
        psycopg_url(url),
        min_size=1,
        max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
    )


_SETUP_LOCK = 0x4C47534554  # "LGSET"


@contextmanager
def _one_at_a_time(pool: Any, timeout_seconds: float = 300.0) -> Iterator[None]:
    """Hold a Postgres advisory lock while LangGraph creates or upgrades its tables.

    Several workers starting together on a new database would otherwise race in
    ``setup()`` (both insert the same migration row). The lock is *tried* in a
    loop rather than waited for: ``setup()`` runs ``CREATE INDEX CONCURRENTLY``,
    which waits for every open transaction, and a worker blocked in
    ``pg_advisory_lock`` is one, so a blocking wait deadlocks (seen in a load test).
    """
    deadline = time.monotonic() + timeout_seconds
    with pool.connection() as connection:
        while True:
            row = connection.execute(
                "SELECT pg_try_advisory_lock(%s) AS ok", (_SETUP_LOCK,)
            ).fetchone()
            if row and (row["ok"] if isinstance(row, dict) else row[0]):
                break
            if time.monotonic() > deadline:
                raise TimeoutError("Another worker has been setting up the database for too long")
            time.sleep(0.2)
        try:
            yield
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_SETUP_LOCK,))


def open_persistence(
    store_url: str | Path | None = None,
    *,
    checkpoint_url: str | Path | None = None,
    memory_url: str | Path | None = None,
) -> Persistence:
    """Open the business tables, the checkpointer and the memory store.

    ``store_url``: ``None`` for in-memory SQLite, a path or ``sqlite:///`` URL for
    a file, or a ``postgresql://`` URL. ``checkpoint_url`` and ``memory_url``
    default to the same Postgres database when ``store_url`` is one, and to
    in-memory otherwise; a path puts them in a SQLite file.
    """
    store = Store(create_store_engine(store_url))
    closers: list[Callable[[], None]] = []
    pools: dict[str, Any] = {}

    def pool_for(url: str) -> Any:
        key = psycopg_url(url)
        if key not in pools:
            pools[key] = _postgres_pool(url)
            closers.append(pools[key].close)
        return pools[key]

    shared = str(store_url) if is_postgres_url(store_url) else None
    checkpoint_target = checkpoint_url if checkpoint_url is not None else shared
    memory_target = memory_url if memory_url is not None else shared

    if is_postgres_url(checkpoint_target):
        from langgraph.checkpoint.postgres import PostgresSaver

        pool = pool_for(str(checkpoint_target))
        checkpointer: Any = PostgresSaver(pool)
        with _one_at_a_time(pool):
            checkpointer.setup()
    else:
        from langgraph.checkpoint.sqlite import SqliteSaver

        connection = _sqlite(checkpoint_target)
        closers.append(connection.close)
        checkpointer = SqliteSaver(connection)

    # No ``index`` is configured on any of the memory stores: memory is read by
    # user id, and no embedding of what a user asked is ever created.
    if is_postgres_url(memory_target):
        from langgraph.store.postgres import PostgresStore

        pool = pool_for(str(memory_target))
        memory: Any = PostgresStore(pool)
        with _one_at_a_time(pool):
            memory.setup()
    elif memory_target is not None:
        from langgraph.store.sqlite import SqliteStore

        connection = _sqlite(memory_target)
        connection.isolation_level = None  # autocommit, as the store expects
        closers.append(connection.close)
        memory = SqliteStore(connection)
        memory.setup()
    else:
        from langgraph.store.memory import InMemoryStore

        memory = InMemoryStore()

    from finops_agent.memory.migrate import migrate_user_settings
    from finops_agent.memory.user_memory import UserMemory

    migrate_user_settings(store.engine, UserMemory(memory))
    return Persistence(store, checkpointer, memory, closers)
