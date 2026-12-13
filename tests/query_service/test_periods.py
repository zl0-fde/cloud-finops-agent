from datetime import UTC, date, datetime

import pytest

from finops_agent.query_service.periods import (
    business_today,
    close_date,
    month_bounds,
    period_range,
    publish_deadline,
    resolve_period_phrase,
    shift_period,
)


def test_business_day_follows_business_time_not_utc():
    # 16:30 UTC on 31 March is already 1 April in UTC+8 business time.
    now = datetime(2026, 3, 31, 16, 30, tzinfo=UTC)
    assert business_today(now) == date(2026, 4, 1)
    with pytest.raises(ValueError):
        business_today(datetime(2026, 3, 31, 16, 30))


def test_month_bounds_are_half_open():
    assert month_bounds("2026-02") == (date(2026, 2, 1), date(2026, 3, 1))
    assert month_bounds("2025-12") == (date(2025, 12, 1), date(2026, 1, 1))


def test_period_arithmetic_crosses_years():
    assert shift_period("2026-01", -1) == "2025-12"
    assert period_range("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]


def test_close_calendar_differs_by_source():
    assert close_date("AWS", "2026-03") == date(2026, 4, 20)
    assert close_date("ONPREM", "2026-03") == date(2026, 3, 31)
    # 20 June 2026 is a Saturday: two business days later is Tuesday 23 June.
    assert publish_deadline("AWS", "2026-05") == date(2026, 6, 23)


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("last month", ("2026-03", "2026-03")),
        ("Last 3 months", ("2026-01", "2026-03")),
        ("2025-07", ("2025-07", "2025-07")),
        ("March", ("2026-03", "2026-03")),
        ("july", ("2025-07", "2025-07")),
        ("Jul 2025", ("2025-07", "2025-07")),
        ("this month", ("2026-04", "2026-04")),
    ],
)
def test_period_phrases_resolve_from_the_business_date(phrase, expected):
    resolved = resolve_period_phrase(phrase, date(2026, 4, 8))
    assert (resolved.start, resolved.end) == expected


@pytest.mark.parametrize("phrase", ["recently", "last 99 months", "Q1", "a while ago"])
def test_unknown_period_phrases_are_not_guessed(phrase):
    assert resolve_period_phrase(phrase, date(2026, 4, 8)) is None
