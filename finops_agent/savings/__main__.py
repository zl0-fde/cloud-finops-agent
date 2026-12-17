"""python -m finops_agent.savings: measure carried-out proposals (daily, from cron).

Reads FINOPS_STORE_URL and FINOPS_GOLD_PATH like the API. The ticket statuses come
from the ticketing system configured for the deployment.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, date, datetime

from finops_agent.persistence.store import Store, create_store_engine
from finops_agent.query_service.executor import DuckDBExecutor
from finops_agent.query_service.service import QueryService
from finops_agent.savings.realisation import run
from finops_agent.ticketing.factory import tickets_from_env


def main() -> int:
    store = Store(create_store_engine(os.environ.get("FINOPS_STORE_URL") or "build/finops.db"))
    executor = DuckDBExecutor(os.environ.get("FINOPS_GOLD_PATH") or "build/gold/small.duckdb")
    as_of = os.environ.get("FINOPS_AS_OF", "").strip()
    today = date.fromisoformat(as_of) if as_of and as_of != "system" else datetime.now(UTC).date()
    try:
        report = run(store, tickets_from_env(), QueryService(executor), today)
    finally:
        executor.close()
    print(json.dumps(report.counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
