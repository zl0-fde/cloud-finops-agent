"""Billing periods, the business time zone and the financial close calendar.

Periods are resolved by code, never by the model. "Last month" means the
previous calendar month in the business time zone (UTC+8), and a month
is only reported once finance has closed it.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

# The business time zone has no daylight saving, so a fixed offset is exact and avoids a
# dependency on the IANA time zone database (absent on Windows by default).
BUSINESS_TZ = timezone(timedelta(hours=8), "UTC+08:00")

CLOUD_PROVIDERS = ("AWS", "AZURE")
ALL_PROVIDERS = ("AWS", "AZURE", "ONPREM")

CLOUD_CLOSE_DAY = 20  # Cloud bills for month M close on the 20th of month M+1.
PUBLISH_TARGET_BUSINESS_DAYS = 2  # Gold is published within two business days of close.

_PERIOD = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_MONTHS = {name.lower(): index for index, name in enumerate(calendar.month_name) if name} | {
    name.lower(): index for index, name in enumerate(calendar.month_abbr) if name
}


def parse_period(period: str) -> tuple[int, int]:
    match = _PERIOD.match(period)
    if not match:
        raise ValueError(f"period must be YYYY-MM, got {period!r}")
    return int(match.group(1)), int(match.group(2))


def format_period(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def shift_period(period: str, months: int) -> str:
    year, month = parse_period(period)
    index = year * 12 + (month - 1) + months
    return format_period(index // 12, index % 12 + 1)


def next_period(period: str) -> str:
    return shift_period(period, 1)


def previous_period(period: str) -> str:
    return shift_period(period, -1)


def period_range(start: str, end: str) -> list[str]:
    if end < start:
        raise ValueError("end period is before start period")
    periods = [start]
    while periods[-1] < end:
        periods.append(next_period(periods[-1]))
    return periods


def period_of(day: date) -> str:
    return format_period(day.year, day.month)


def month_bounds(period: str) -> tuple[date, date]:
    """Half-open date range ``[first day, first day of next month)``."""
    year, month = parse_period(period)
    next_year, next_month = parse_period(next_period(period))
    return date(year, month, 1), date(next_year, next_month, 1)


def business_today(now: datetime) -> date:
    """The calendar date in the business time zone for an aware timestamp."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(BUSINESS_TZ).date()


def add_business_days(day: date, count: int) -> date:
    current = day
    remaining = count
    while remaining > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            remaining -= 1
    return current


def close_date(provider: str, period: str) -> date:
    """The day finance closes ``period`` for ``provider``.

    Cloud bills close on the 20th of the following month; the on-prem private
    cloud closes on the last day of the month itself.
    """
    year, month = parse_period(period)
    if provider == "ONPREM":
        return date(year, month, calendar.monthrange(year, month)[1])
    next_year, next_month = parse_period(next_period(period))
    return date(next_year, next_month, CLOUD_CLOSE_DAY)


def publish_deadline(provider: str, period: str) -> date:
    """The latest day a closed month should be queryable in Gold.

    The actual publication date is data: it is read from the publication table.
    """
    return add_business_days(close_date(provider, period), PUBLISH_TARGET_BUSINESS_DAYS)


@dataclass(frozen=True)
class ResolvedPeriod:
    start: str
    end: str
    phrase: str

    @property
    def is_single_month(self) -> bool:
        return self.start == self.end


def resolve_period_phrase(phrase: str, today: date) -> ResolvedPeriod | None:
    """Turn a relative or named period into billing months.

    Returns ``None`` when the phrase is not recognised, so the caller asks the
    user instead of guessing.
    """
    text = " ".join(phrase.lower().split())
    current = period_of(today)

    if _PERIOD.match(text):
        return ResolvedPeriod(text, text, phrase)
    if text in {"last month", "previous month", "prior month"}:
        last = previous_period(current)
        return ResolvedPeriod(last, last, phrase)
    if text in {"this month", "current month", "month to date", "mtd"}:
        return ResolvedPeriod(current, current, phrase)

    last_n = re.match(r"^(?:last|past|previous) (\d{1,2}) months$", text)
    if last_n:
        count = int(last_n.group(1))
        if 1 <= count <= 24:
            end = previous_period(current)
            return ResolvedPeriod(shift_period(end, -(count - 1)), end, phrase)
        return None

    named = re.match(r"^([a-z]+)(?: (\d{4}))?$", text)
    if named and named.group(1) in _MONTHS:
        month = _MONTHS[named.group(1)]
        if named.group(2):
            year = int(named.group(2))
        else:
            # A bare month name means its most recent occurrence, not a future one.
            year = today.year if month <= today.month else today.year - 1
        resolved = format_period(year, month)
        return ResolvedPeriod(resolved, resolved, phrase)
    return None
