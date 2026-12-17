"""Per-user limits: refused before any work, counted the same by every worker."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from finops_agent.api.serve import create_served_app
from finops_agent.identity.seed import DEPARTMENT_MANAGER, PROJECT_OWNER
from finops_agent.persistence.store import Store
from finops_agent.runtime.guard import GuardSettings, LimitExceeded, UsageGuard
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import COST_BASIS

JULY = f"How much did {COST_BASIS.project_id} spend in July 2025?"
NOON = datetime(2026, 6, 22, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_the_rate_limit_is_per_user_and_slides():
    clock = Clock()
    guard = UsageGuard(Store(), GuardSettings(per_minute=3, daily_tokens=0), monotonic=clock)
    for _ in range(3):
        guard.admit("a")
    with pytest.raises(LimitExceeded) as refused:
        guard.admit("a")
    assert refused.value.reason == "rate" and 1 <= refused.value.retry_after <= 61
    guard.admit("b")  # another user is not affected
    clock.now = 61
    guard.admit("a")  # the window has moved on


def test_the_daily_budget_is_shared_through_the_database_and_resets_at_midnight():
    store = Store()
    first = UsageGuard(store, GuardSettings(per_minute=0, daily_tokens=1000), now=lambda: NOON)
    second = UsageGuard(store, GuardSettings(per_minute=0, daily_tokens=1000), now=lambda: NOON)
    first.admit("a")
    first.record("a", 600, 100)
    second.admit("a")  # 700 used: still under
    second.record("a", 250, 50)
    with pytest.raises(LimitExceeded) as refused:
        first.admit("a")  # 1000 used, seen by the other worker too
    assert refused.value.reason == "daily_tokens"
    assert refused.value.retry_after == 12 * 3600
    assert store.usage_on("a", "2026-06-22") == {
        "requests": 2,
        "input_tokens": 850,
        "output_tokens": 150,
    }
    tomorrow = UsageGuard(
        store,
        GuardSettings(per_minute=0, daily_tokens=1000),
        now=lambda: datetime(2026, 6, 23, 0, 1, tzinfo=UTC),
    )
    tomorrow.admit("a")


def test_a_refused_request_calls_no_model_and_no_tool(gold_path):
    with build_local_runtime(
        gold_path, as_of=COST_BASIS.as_of, guard=GuardSettings(per_minute=1, daily_tokens=0)
    ) as runtime:
        token = runtime.token_for(PROJECT_OWNER)
        runtime.service.ask(token, JULY)
        calls = len(runtime.haiku.calls) + len(runtime.sonnet.calls)
        with pytest.raises(LimitExceeded):
            runtime.service.ask(token, JULY)
        assert len(runtime.haiku.calls) + len(runtime.sonnet.calls) == calls


def test_tokens_of_a_resumed_thread_are_counted_once(gold_path):
    with build_local_runtime(
        gold_path, as_of=COST_BASIS.as_of, guard=GuardSettings(per_minute=0, daily_tokens=10**9)
    ) as runtime:
        token = runtime.token_for(PROJECT_OWNER)
        waiting = runtime.service.ask(token, f"How much did {COST_BASIS.project_id} cost?")
        day = datetime.now(UTC).date().isoformat()
        before = runtime.store.usage_on(PROJECT_OWNER.user_id, day)
        done = runtime.service.reply(token, waiting.thread_id, "July 2025")
        after = runtime.store.usage_on(PROJECT_OWNER.user_id, day)
        total = done.usage["input_tokens"] + done.usage["output_tokens"]
        assert after["requests"] == 2
        assert (after["input_tokens"] + after["output_tokens"]) == total
        assert before["input_tokens"] > 0


def test_the_api_answers_429_with_retry_after(gold_path, tmp_path):
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
        "FINOPS_RATE_LIMIT_PER_MINUTE": "2",
    }
    with TestClient(create_served_app(env)) as client:
        token = client.post("/demo/login", json={"user_id": "omar.lim"}).json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}
        for _ in range(2):
            assert (
                client.post("/v1/questions", json={"question": JULY}, headers=auth).status_code
                == 200
            )
        refused = client.post("/v1/questions/stream", json={"question": JULY}, headers=auth)
        assert refused.status_code == 429
        assert refused.json()["reason"] == "rate" and int(refused.headers["retry-after"]) >= 1
        other = client.post("/demo/login", json={"user_id": DEPARTMENT_MANAGER.user_id}).json()
        assert client.post(
            "/v1/questions", json={"question": JULY},
            headers={"Authorization": f"Bearer {other['access_token']}"},
        ).status_code == 200  # fmt: skip


# ---------------------------------------------------------------- shared window


@pytest.fixture
def redis_client():
    """A real Redis if FINOPS_TEST_REDIS_URL is set, else the in-process stand-in."""
    import os

    url = os.environ.get("FINOPS_TEST_REDIS_URL")
    if url:
        import redis

        client = redis.Redis.from_url(url)
        client.flushdb()
        yield client
        client.flushdb()
    else:
        fakeredis = pytest.importorskip("fakeredis")
        yield fakeredis.FakeRedis()


def test_two_workers_share_one_window_in_redis(redis_client):
    from finops_agent.runtime.guard import RedisWindow

    settings = GuardSettings(per_minute=3, daily_tokens=0)
    workers = [UsageGuard(Store(), settings) for _ in range(2)]
    for worker in workers:
        worker.use_window(RedisWindow(redis_client, 3))
    workers[0].admit("a")
    workers[1].admit("a")
    workers[0].admit("a")
    with pytest.raises(LimitExceeded) as refused:
        workers[1].admit("a")  # the fourth in a minute, counted across both workers
    assert refused.value.reason == "rate" and 1 <= refused.value.retry_after <= 61
    workers[1].admit("b")  # per user
    assert redis_client.ttl("finops:rate:a") > 0  # keys expire on their own


def test_an_unreachable_redis_lets_requests_through_and_is_counted():
    from finops_agent.observability.metrics import reset_metrics
    from finops_agent.runtime.guard import RedisWindow

    class Down:
        def register_script(self, script):
            def run(keys, args):
                raise ConnectionError("redis is down")

            return run

    counters = reset_metrics()
    guard = UsageGuard(Store(), GuardSettings(per_minute=1, daily_tokens=0))
    guard.use_window(RedisWindow(Down(), 1))
    for _ in range(5):
        guard.admit("a")  # never refused while the limiter is down
    assert counters.rate_limited.labels("redis_unavailable")._value.get() == 5


def test_settings_read_the_redis_url():
    assert GuardSettings.from_env({}).redis_url is None
    assert GuardSettings.from_env({"FINOPS_REDIS_URL": "redis://cache:6379/0"}).redis_url == (
        "redis://cache:6379/0"
    )
