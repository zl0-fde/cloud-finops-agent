"""python -m finops_agent.notifications dispatch | check-data

- ``dispatch``: send pending notifications (every few minutes, from cron).
- ``check-data``: queue a notification for every source whose cost data is late
  (daily, with the other jobs).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, date, datetime

from finops_agent.notifications.service import channels_from_env, dispatch, notify_late_data
from finops_agent.persistence.store import Store, create_store_engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m finops_agent.notifications")
    parser.add_argument("command", choices=("dispatch", "check-data"))
    options = parser.parse_args(argv)
    store = Store(create_store_engine(os.environ.get("FINOPS_STORE_URL") or "build/finops.db"))
    if options.command == "dispatch":
        print(json.dumps(dispatch(store, channels_from_env())))
        return 0
    from finops_agent.observability.freshness import data_freshness

    as_of = (os.environ.get("FINOPS_AS_OF") or "").strip()
    today = date.fromisoformat(as_of) if as_of and as_of != "system" else datetime.now(UTC).date()
    gold = os.environ.get("FINOPS_GOLD_PATH") or "build/gold/small.duckdb"
    print(json.dumps({"queued": notify_late_data(store, data_freshness(gold, today))}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
