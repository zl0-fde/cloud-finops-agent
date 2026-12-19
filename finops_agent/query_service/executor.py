"""Runs built SQL. DuckDB locally; Athena has the same interface in production."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import duckdb


class QueryTimeout(Exception):
    pass


class QueryFailed(Exception):
    """The engine rejected or failed the query. Carries no SQL text or values."""


@dataclass(frozen=True)
class ExecutionResult:
    query_id: str
    columns: tuple[str, ...]
    rows: list[dict[str, Any]]
    elapsed_ms: int
    engine: str


class Executor(Protocol):
    engine: str

    def execute(
        self, sql: str, params: tuple[str, ...], *, timeout_seconds: float
    ) -> ExecutionResult: ...


class DuckDBExecutor:
    """Read-only execution against the local Gold database."""

    engine = "duckdb"

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        if not self._path.exists():
            raise FileNotFoundError(
                f"Gold database not found at {self._path}. "
                "Build it with: python -m finops_agent.synthetic"
            )
        # Queries in flight, and a condition to wait for them when the file changes.
        self._active = 0
        self._swapping = False
        self._changed = threading.Condition()
        self._identity = self._file_identity()
        self._connection = duckdb.connect(str(self._path), read_only=True)

    def _file_identity(self) -> tuple[int, int] | None:
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            return None
        return (stat.st_ino, stat.st_mtime_ns)

    def _begin(self) -> duckdb.DuckDBPyConnection:
        """Register a query and return the connection to the file now at the path.

        The billing import replaces the file atomically. An open connection keeps
        reading the old copy, and DuckDB hands a new connection to the same path the
        database already open in this process, so the old connection must be closed
        first: new queries wait while the ones in flight finish (they are bounded by
        their timeout), then the file is opened again.
        """
        with self._changed:
            while self._swapping:
                self._changed.wait()
            identity = self._file_identity()
            if identity is not None and identity != self._identity:
                self._swapping = True
                try:
                    while self._active:
                        self._changed.wait()
                    self._connection.close()
                    self._connection = duckdb.connect(str(self._path), read_only=True)
                    self._identity = identity
                finally:
                    self._swapping = False
                    self._changed.notify_all()
            self._active += 1
            return self._connection

    def _end(self) -> None:
        with self._changed:
            self._active -= 1
            self._changed.notify_all()

    def close(self) -> None:
        self._connection.close()

    def execute(
        self, sql: str, params: tuple[str, ...], *, timeout_seconds: float
    ) -> ExecutionResult:
        connection = self._begin()
        try:
            return self._run(connection, sql, params, timeout_seconds)
        finally:
            self._end()

    def _run(
        self,
        connection: duckdb.DuckDBPyConnection,
        sql: str,
        params: tuple[str, ...],
        timeout_seconds: float,
    ) -> ExecutionResult:
        # A cursor per call keeps concurrent tool calls from sharing state.
        cursor = connection.cursor()
        timed_out = threading.Event()

        def cancel() -> None:
            timed_out.set()
            cursor.interrupt()

        timer = threading.Timer(timeout_seconds, cancel)
        started = time.perf_counter()
        timer.start()
        try:
            cursor.execute(sql, list(params))
            columns = tuple(column[0] for column in cursor.description)
            rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        except duckdb.InterruptException as exc:
            raise QueryTimeout(f"Query cancelled after {timeout_seconds}s") from exc
        except duckdb.Error as exc:
            # Engine messages can quote SQL and values; callers get the type only.
            raise QueryFailed(type(exc).__name__) from exc
        finally:
            timer.cancel()
            cursor.close()
        if timed_out.is_set():
            raise QueryTimeout(f"Query cancelled after {timeout_seconds}s")
        return ExecutionResult(
            query_id=f"q-{uuid.uuid4().hex[:12]}",
            columns=columns,
            rows=rows,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            engine=self.engine,
        )
