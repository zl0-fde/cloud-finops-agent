"""A last check on SQL before it reaches the engine.

The builder already produces only catalog identifiers and bound values. This
guard parses the final text anyway, so a bug in the builder cannot turn into a
write, a second statement or a read from a table outside the allow-list.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp

_FORBIDDEN = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Command,
    exp.Copy,
    exp.Pragma,
    exp.Attach,
    exp.Detach,
)


class UnsafeSql(Exception):
    pass


def assert_safe_select(sql: str, *, schema: str, allowed_relations: frozenset[str]) -> None:
    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        raise UnsafeSql(f"SQL does not parse: {exc}") from exc
    if len(statements) != 1 or statements[0] is None:
        raise UnsafeSql("Exactly one statement is allowed")
    statement = statements[0]
    if not isinstance(statement, exp.Select):
        raise UnsafeSql("Only SELECT statements are allowed")
    for node in statement.walk():
        if isinstance(node, _FORBIDDEN):
            raise UnsafeSql(f"Forbidden statement type: {type(node).__name__}")
    cte_names = {cte.alias_or_name for cte in statement.find_all(exp.CTE)}
    for table in statement.find_all(exp.Table):
        if not table.db and table.name in cte_names:
            continue
        if table.db != schema or table.name not in allowed_relations:
            raise UnsafeSql(f"Table not allowed: {table.sql()}")


def transpiles_to(sql: str, dialect: str) -> str:
    """Render the SQL in another dialect; raises if it cannot be expressed."""
    return sqlglot.transpile(sql, read="duckdb", write=dialect, unsupported_level="raise")[0]
