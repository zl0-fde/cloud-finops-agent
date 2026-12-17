"""Is the cost data as recent as it should be?

Each source's month is published into Gold after the provider closes the bill
(``gold.gold_publications``). By ``deadline_day`` of a month, last month should
be published (``FINOPS_PUBLISH_DEADLINE_DAY``, 25 by default: AWS and Azure close
around the 20th). A source behind that is **stale**.

Stale data does not make the service unready: answers stay right, they say which
month is the latest closed one. It is reported on ``/readyz`` (as information),
as ``finops_data_months_behind{provider}`` on ``/metrics``, and alerted on.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

DEFAULT_DEADLINE_DAY = 25


def deadline_day() -> int:
    raw = (os.environ.get("FINOPS_PUBLISH_DEADLINE_DAY") or "").strip()
    try:
        return min(28, max(1, int(raw))) if raw else DEFAULT_DEADLINE_DAY
    except ValueError:
        return DEFAULT_DEADLINE_DAY


def _month(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def expected_latest(today: date, deadline: int = DEFAULT_DEADLINE_DAY) -> str:
    """The latest month every source should have published by ``today``."""
    last_month_end = today.replace(day=1) - timedelta(days=1)
    if today.day >= deadline:
        return _month(last_month_end)
    return _month(last_month_end.replace(day=1) - timedelta(days=1))


def months_between(earlier: str, later: str) -> int:
    (y1, m1), (y2, m2) = (map(int, earlier.split("-")), map(int, later.split("-")))
    return (y2 - y1) * 12 + (m2 - m1)


def data_freshness(
    gold_path: Path | str, today: date, deadline: int | None = None
) -> list[dict[str, Any]]:
    """One row per source: what is published, what should be, and how far behind."""
    import duckdb

    deadline = deadline or deadline_day()
    wanted = expected_latest(today, deadline)
    with duckdb.connect(str(gold_path), read_only=True) as connection:
        rows = connection.execute(
            "SELECT provider, max(billing_period), max(published_date) "
            "FROM gold.gold_publications WHERE published_date <= ? GROUP BY provider "
            "ORDER BY provider",
            [today],
        ).fetchall()
    result = []
    for provider, latest, published in rows:
        behind = max(0, months_between(latest, wanted))
        result.append(
            {
                "provider": provider,
                "latest_period": latest,
                "published_on": published.isoformat() if published else None,
                "expected_period": wanted,
                "months_behind": behind,
                "stale": behind > 0,
            }
        )
    return result
