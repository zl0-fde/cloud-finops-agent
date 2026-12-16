"""Limits per user, checked before any model is called.

- **Rate**: at most ``per_minute`` requests (questions, replies, reviews) in any
  60 seconds. Kept in the process: with several workers each counts its own, so
  the effective limit is ``per_minute`` times the number of workers.
- **Daily token budget**: at most ``daily_tokens`` model tokens (input + output)
  per user per UTC day, counted in the business tables, so every worker and every
  restart sees the same total. A request that starts under the budget finishes;
  the next one is refused.

A refusal is raised as ``LimitExceeded`` with a ``retry_after`` in seconds; the
API answers 429 with a ``Retry-After`` header. Nothing is queried and no model
is called for a refused request.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from finops_agent.observability.metrics import metrics


class LimitExceeded(Exception):
    def __init__(self, reason: str, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after = max(1, int(retry_after))


@dataclass(frozen=True)
class GuardSettings:
    per_minute: int = 30
    daily_tokens: int = 1_000_000  # 0 turns the budget off

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GuardSettings:
        env = os.environ if env is None else env
        return cls(
            per_minute=int(env.get("FINOPS_RATE_LIMIT_PER_MINUTE") or cls.per_minute),
            daily_tokens=int(env.get("FINOPS_DAILY_TOKEN_BUDGET") or cls.daily_tokens),
        )


class UsageStore:
    """What the guard needs from the business tables (``Store``)."""

    def add_usage(self, user_id: str, day: str, **counts: int) -> None: ...

    def usage_on(self, user_id: str, day: str) -> dict[str, int]: ...


class UsageGuard:
    def __init__(
        self,
        store: UsageStore,
        settings: GuardSettings,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._settings = settings
        self._monotonic = monotonic
        self._now = now
        self._recent: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _day(self) -> str:
        return self._now().astimezone(UTC).date().isoformat()

    def admit(self, user_id: str) -> None:
        """Count one request for the user, or raise ``LimitExceeded``."""
        if self._settings.daily_tokens:
            used = self._store.usage_on(user_id, self._day())
            if used["input_tokens"] + used["output_tokens"] >= self._settings.daily_tokens:
                metrics().rate_limited.labels("daily_tokens").inc()
                tomorrow = (self._now().astimezone(UTC) + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                raise LimitExceeded(
                    "daily_tokens",
                    "Your daily allowance of model use is spent. It resets at 00:00 UTC.",
                    int((tomorrow - self._now().astimezone(UTC)).total_seconds()),
                )
        if self._settings.per_minute:
            moment = self._monotonic()
            with self._lock:
                window = self._recent.setdefault(user_id, deque())
                while window and moment - window[0] >= 60:
                    window.popleft()
                if len(window) >= self._settings.per_minute:
                    metrics().rate_limited.labels("rate").inc()
                    raise LimitExceeded(
                        "rate",
                        "Too many requests in the last minute. Please wait a moment.",
                        int(60 - (moment - window[0])) + 1,
                    )
                window.append(moment)

    def record(self, user_id: str, input_tokens: int, output_tokens: int) -> None:
        self._store.add_usage(
            user_id, self._day(), requests=1, input_tokens=input_tokens,
            output_tokens=output_tokens,
        )  # fmt: skip
