"""python -m finops_agent.memory [--window-days 90]

The daily memory summary, meant for cron:

    15 2 * * *  docker compose run --rm api python -m finops_agent.memory

It reads the same environment variables as the API (``FINOPS_STORE_URL``,
``FINOPS_MEMORY_URL``, ``FINOPS_MODEL_PROVIDER``), so it summarises with the
same database and the same small model. Users with no new question are skipped
without a model call. The output is counts only: no user id, question or topic.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping

from finops_agent.agents.factory import build_models
from finops_agent.agents.reasoner import ModelRouter
from finops_agent.api.serve import ServeSettings
from finops_agent.clock import Clock, system_clock
from finops_agent.memory.summarise import WINDOW_DAYS, run_daily_summary
from finops_agent.memory.user_memory import UserMemory
from finops_agent.persistence.backends import open_persistence


def run(
    env: Mapping[str, str] | None = None,
    *,
    window_days: int = WINDOW_DAYS,
    clock: Clock = system_clock,
) -> dict[str, int]:
    """Questions are stamped with the real time they were asked, so the window is
    measured on the real clock, not on the fixed business date of the demo data."""
    env = os.environ if env is None else env
    settings = ServeSettings.from_env(env)
    with open_persistence(
        settings.store_url, checkpoint_url=settings.checkpoint_url, memory_url=settings.memory_url
    ) as persistence:
        memory = UserMemory(persistence.memory)
        report = run_daily_summary(
            persistence.store,
            memory,
            ModelRouter(build_models(env)),
            clock,
            window_days=window_days,
            known_users=memory.users(),
        )
    return report.as_dict()


def main() -> int:
    parser = argparse.ArgumentParser(description="Summarise what each user keeps asking about")
    parser.add_argument("--window-days", type=int, default=WINDOW_DAYS)
    options = parser.parse_args()
    print(json.dumps(run(window_days=options.window_days)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
