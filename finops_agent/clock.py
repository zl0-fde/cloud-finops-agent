"""One injectable clock, so "today" can be fixed in demos and tests."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time

from finops_agent.query_service.periods import BUSINESS_TZ

Clock = Callable[[], datetime]


def system_clock() -> datetime:
    return datetime.now(UTC)


def fixed_clock(business_date: str | date) -> Clock:
    """A clock stopped at noon, business time, on the given date."""
    day = date.fromisoformat(business_date) if isinstance(business_date, str) else business_date
    moment = datetime.combine(day, time(12, 0), tzinfo=BUSINESS_TZ)
    return lambda: moment
