"""Which ticketing system a deployment uses.

- ``FINOPS_JIRA_URL`` set: Jira Cloud or Data Center (``jira.py``).
- Otherwise the stand-in tracker, kept in ``FINOPS_TICKETS_URL`` (by default the
  same database as the business tables, in its own ``tickets`` table), so its
  tickets survive restarts and the daily jobs see the same tickets as the API.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from finops_agent.persistence.store import create_store_engine
from finops_agent.ticketing.tracker import TicketTracker


def tracker_for(url: str | None) -> TicketTracker:
    return TicketTracker(create_store_engine(url) if url else None)


def tickets_from_env(env: Mapping[str, str] | None = None) -> Any:
    env = os.environ if env is None else env
    if (env.get("FINOPS_JIRA_URL") or "").strip():
        from finops_agent.ticketing.jira import JiraTickets

        return JiraTickets.from_env(env)
    url = (env.get("FINOPS_TICKETS_URL") or env.get("FINOPS_STORE_URL") or "").strip()
    return tracker_for(url or "build/finops.db")
