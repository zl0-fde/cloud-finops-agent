"""python -m finops_agent.anomalies: find cost anomalies in the latest closed month (daily)."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, date, datetime

from finops_agent.anomalies.detector import AnomalySettings, detect
from finops_agent.persistence.store import Store, create_store_engine
from finops_agent.query_service.executor import DuckDBExecutor
from finops_agent.query_service.service import QueryService


def main() -> int:
    store = Store(create_store_engine(os.environ.get("FINOPS_STORE_URL") or "build/finops.db"))
    executor = DuckDBExecutor(os.environ.get("FINOPS_GOLD_PATH") or "build/gold/small.duckdb")
    as_of = (os.environ.get("FINOPS_AS_OF") or "").strip()
    today = date.fromisoformat(as_of) if as_of and as_of != "system" else datetime.now(UTC).date()
    try:
        report = detect(QueryService(executor), store, today, AnomalySettings.from_env())
    finally:
        executor.close()
    if report.new:
        from finops_agent.notifications.service import notify_new_anomalies

        notify_new_anomalies(store, report.new)
    print(json.dumps({"period": report.period, "checked": report.checked,
                      "found": len(report.found), "new": len(report.new)}))  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
