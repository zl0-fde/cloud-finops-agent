"""Limits per user, checked before any model is called.

- **Rate**: at most ``per_minute`` requests (questions, replies, reviews) in any
  60 seconds. With ``FINOPS_REDIS_URL`` set, the window is kept in Redis and is
  the same for every worker and every replica; without it, each process keeps its
  own (the limit is then per worker). If Redis cannot be reached, requests are let
  through (the daily budget still applies), logged, and counted in
  ``finops_rate_limited_total{reason="redis_unavailable"}``: an outage of the
  limiter must not become an outage of the service.
- **Daily token budget**: at most ``daily_tokens`` model tokens (input + output)
  per user per UTC day, counted in the business tables, so every worker and every
  restart sees the same total. A request that starts under the budget finishes;
  the next one is refused.

A refusal is raised as ``LimitExceeded`` with a ``retry_after`` in seconds; the
API answers 429 with a ``Retry-After`` header. Nothing is queried and no model
is called for a refused request.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from finops_agent.observability.metrics import metrics

_log = logging.getLogger("finops_agent.guard")


class LimitExceeded(Exception):
    def __init__(self, reason: str, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_after = max(1, int(retry_after))


@dataclass(frozen=True)
class GuardSettings:
    per_minute: int = 30
    daily_tokens: int = 1_000_000  # 0 turns the budget off
    redis_url: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GuardSettings:
        env = os.environ if env is None else env
        return cls(
            per_minute=int(env.get("FINOPS_RATE_LIMIT_PER_MINUTE") or cls.per_minute),
            daily_tokens=int(env.get("FINOPS_DAILY_TOKEN_BUDGET") or cls.daily_tokens),
            redis_url=(env.get("FINOPS_REDIS_URL") or "").strip() or None,
        )


class UsageStore:
    """What the guard needs from the business tables (``Store``)."""

    def add_usage(self, user_id: str, day: str, **counts: int) -> None: ...

    def usage_on(self, user_id: str, day: str) -> dict[str, int]: ...


# One atomic step: drop entries older than the window, count, and add this request
# if there is room. Redis's own clock is used, so every worker agrees on "now".
# Returns 0 when admitted, else the milliseconds until the oldest entry leaves.
_WINDOW_SCRIPT = """
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) < limit then
  redis.call('ZADD', KEYS[1], now, ARGV[3])
  redis.call('PEXPIRE', KEYS[1], window + 1000)
  return 0
end
local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
return math.max(1, tonumber(oldest[2]) + window - now)
"""


class RedisWindow:
    """The per-minute window shared by every worker, in Redis."""

    def __init__(self, client: Any, per_minute: int, prefix: str = "finops:rate:") -> None:
        self._client = client
        self._per_minute = per_minute
        self._prefix = prefix
        self._script = client.register_script(_WINDOW_SCRIPT)

    @classmethod
    def from_url(cls, url: str, per_minute: int) -> RedisWindow:
        import redis

        return cls(
            redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5),
            per_minute,
        )

    def admit(self, user_id: str) -> int:
        """0 if admitted, else seconds to wait. Raises on a Redis error."""
        wait_ms = int(
            self._script(
                keys=[self._prefix + user_id],
                args=[60_000, self._per_minute, uuid.uuid4().hex],
            )
        )
        return 0 if wait_ms == 0 else wait_ms // 1000 + 1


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
        self._shared = (
            RedisWindow.from_url(settings.redis_url, settings.per_minute)
            if settings.redis_url and settings.per_minute
            else None
        )

    def use_window(self, window: RedisWindow) -> None:
        """Use this shared window (tests pass one on a stand-in Redis)."""
        self._shared = window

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
        if self._settings.per_minute and self._shared is not None:
            try:
                wait = self._shared.admit(user_id)
            except Exception as exc:
                metrics().rate_limited.labels("redis_unavailable").inc()
                _log.warning("rate limit store unavailable; request let through",
                             extra={"error_type": type(exc).__name__})  # fmt: skip
                return
            if wait:
                metrics().rate_limited.labels("rate").inc()
                raise LimitExceeded(
                    "rate", "Too many requests in the last minute. Please wait a moment.", wait
                )
            return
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
