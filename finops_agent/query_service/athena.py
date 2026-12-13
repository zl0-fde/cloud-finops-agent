"""The production executor: runs the query service's SQL on Athena.

The SQL builder writes DuckDB SQL. This executor renders it in the Athena
dialect, binds values as positional execution parameters (never by string
formatting into the query), runs it in a governed workgroup, cancels it at the
timeout and converts the result to exact types.

It is tested with a fake client only. Nothing in this repository runs it
against AWS.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

from finops_agent.query_service.executor import ExecutionResult, QueryFailed, QueryTimeout
from finops_agent.query_service.guard import transpiles_to

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_WORKGROUP = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_INTEGER_TYPES = {"tinyint", "smallint", "integer", "int", "bigint"}


def _literal(value: str) -> str:
    """Athena execution parameters are SQL literals, given in placeholder order."""
    if any(ord(character) < 32 for character in value):
        raise QueryFailed("ControlCharacterInParameter")
    return "'" + value.replace("'", "''") + "'"


def _convert(raw: str | None, data_type: str) -> Any:
    if raw is None:
        return None
    kind = data_type.lower()
    if kind in _INTEGER_TYPES:
        return int(raw)
    if kind.startswith("decimal") or kind in {"double", "float", "real"}:
        return Decimal(raw)  # money stays exact
    if kind == "boolean":
        return raw.lower() == "true"
    if kind == "date":
        return date.fromisoformat(raw)
    return raw


class AthenaExecutor:
    engine = "athena"

    def __init__(
        self,
        client: Any,
        *,
        workgroup: str,
        database: str,
        poll_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not _WORKGROUP.fullmatch(workgroup) or not _IDENTIFIER.fullmatch(database):
            raise ValueError("Workgroup and database must be plain identifiers")
        self._client = client
        self._workgroup = workgroup
        self._database = database
        self._poll = poll_seconds
        self._sleep = sleep
        self._clock = clock

    def execute(
        self, sql: str, params: tuple[str, ...], *, timeout_seconds: float
    ) -> ExecutionResult:
        started = self._clock()
        try:
            query = transpiles_to(sql, "athena")
        except Exception as exc:
            raise QueryFailed(type(exc).__name__) from None
        if query.count("?") != len(params):
            raise QueryFailed("ParameterCountMismatch")
        request: dict[str, Any] = {
            "QueryString": query,
            "QueryExecutionContext": {"Database": self._database},
            "WorkGroup": self._workgroup,
        }
        if params:
            request["ExecutionParameters"] = [_literal(str(value)) for value in params]
        try:
            query_id = self._client.start_query_execution(**request)["QueryExecutionId"]
        except Exception as exc:
            raise QueryFailed(type(exc).__name__) from None

        deadline = started + timeout_seconds
        while True:
            status = self._client.get_query_execution(QueryExecutionId=query_id)
            state = status["QueryExecution"]["Status"]["State"]
            if state == "SUCCEEDED":
                break
            if state in ("FAILED", "CANCELLED"):
                raise QueryFailed(f"Athena{state.title()}")
            if self._clock() >= deadline:
                self._client.stop_query_execution(QueryExecutionId=query_id)
                raise QueryTimeout(f"Query {query_id} took longer than {timeout_seconds} s")
            self._sleep(self._poll)

        columns: tuple[str, ...] = ()
        rows: list[dict[str, Any]] = []
        token: str | None = None
        first = True
        while True:
            page_request: dict[str, Any] = {"QueryExecutionId": query_id, "MaxResults": 1000}
            if token:
                page_request["NextToken"] = token
            page = self._client.get_query_results(**page_request)
            info = page["ResultSet"]["ResultSetMetadata"]["ColumnInfo"]
            columns = tuple(column["Name"] for column in info)
            data = page["ResultSet"]["Rows"][1:] if first else page["ResultSet"]["Rows"]
            first = False  # the first page starts with a header row
            for row in data:
                values = row["Data"]
                rows.append(
                    {
                        column["Name"]: _convert(
                            values[index].get("VarCharValue") if index < len(values) else None,
                            column["Type"],
                        )
                        for index, column in enumerate(info)
                    }
                )
            token = page.get("NextToken")
            if not token:
                break
        return ExecutionResult(
            query_id=query_id,
            columns=columns,
            rows=rows,
            elapsed_ms=int((self._clock() - started) * 1000),
            engine=self.engine,
        )

    def close(self) -> None:
        pass
