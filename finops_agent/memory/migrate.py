"""One-time move of the default cost basis from the business tables to memory.

Older databases keep it in a ``user_settings`` table. A user's preferences now
live in one place, the LangGraph Store, so the rows are copied there (without
overwriting a preference the user has set since) and the table is dropped.
"""

from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from finops_agent.memory.user_memory import Preferences, UserMemory
from finops_agent.persistence.store import LEGACY_USER_SETTINGS

_BASES = ("billed_cost", "effective_cost", "list_cost")


def migrate_user_settings(engine: Engine, memory: UserMemory) -> int:
    """Returns the number of users whose default was moved. Safe to call at every start."""
    if LEGACY_USER_SETTINGS not in inspect(engine).get_table_names():
        return 0
    moved = 0
    with engine.begin() as connection:
        rows = connection.execute(
            text(f"SELECT user_id, default_cost_basis FROM {LEGACY_USER_SETTINGS}")
        ).all()
        for user_id, cost_basis in rows:
            current = memory.preferences(user_id)
            if cost_basis in _BASES and current.default_cost_basis is None:
                memory.set_preferences(
                    user_id,
                    Preferences(
                        default_project_id=current.default_project_id,
                        default_cost_basis=cost_basis,
                    ),
                )
                moved += 1
        connection.execute(text(f"DROP TABLE {LEGACY_USER_SETTINGS}"))
    return moved
