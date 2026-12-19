"""Notifications: once per event, sent by the outbox job, retried, never by a model."""

import json

import httpx
import pytest

from finops_agent.notifications.service import (
    MAX_ATTEMPTS,
    EmailChannel,
    LogChannel,
    WebhookChannel,
    channels_from_env,
    dispatch,
    notify_late_data,
    notify_new_anomalies,
    notify_ticket_raised,
)
from finops_agent.persistence.store import Store

ANOMALY = {
    "anomaly_id": "PRJ-0105|*|2026-05|SGD", "project_id": "PRJ-0105", "department_code": "SMC-DATA",
    "service": None, "period": "2026-05", "currency": "SGD", "baseline": "22400.00",
    "actual": "27200.00", "increase": "4800.00", "increase_pct": "21.4",
    "explanation": {"notes": ["SGD: credits and adjustments make up 100.00% of the change."]},
    "fact_ids": ["f-1"], "query_ids": ["q-1"],
}  # fmt: skip


class Recorder:
    name = "recorder"

    def __init__(self, fail_times=0):
        self.sent, self.fail_times = [], fail_times

    def send(self, notification):
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("down")
        self.sent.append(notification)


def test_each_event_is_queued_once_and_sent_once():
    store = Store()
    store.save_anomaly(ANOMALY)
    assert notify_new_anomalies(store, [ANOMALY["anomaly_id"]]) == 1
    assert notify_new_anomalies(store, [ANOMALY["anomaly_id"]]) == 0  # the same event again
    channel = Recorder()
    assert dispatch(store, [channel]) == {"sent": 1, "retry": 0, "failed": 0}
    assert dispatch(store, [channel]) == {"sent": 0, "retry": 0, "failed": 0}
    (sent,) = channel.sent
    assert sent["department_code"] == "SMC-DATA" and "27,200" not in sent["body"]
    assert "SGD 27200.00" in sent["body"] and "one-off" not in sent["subject"]


def test_a_failing_channel_is_retried_then_given_up():
    store = Store()
    notify_late_data(store, [{"provider": "AZURE", "latest_period": "2026-03",
                              "expected_period": "2026-05", "stale": True},
                             {"provider": "AWS", "stale": False}])  # fmt: skip
    flaky = Recorder(fail_times=2)
    assert dispatch(store, [flaky])["retry"] == 1
    assert dispatch(store, [flaky])["retry"] == 1
    assert dispatch(store, [flaky])["sent"] == 1
    dead = Recorder(fail_times=99)
    notify_late_data(store, [{"provider": "ONPREM", "latest_period": "2026-03",
                              "expected_period": "2026-05", "stale": True}])  # fmt: skip
    for _ in range(MAX_ATTEMPTS):
        dispatch(store, [dead])
    (failed,) = store.notifications_list("failed")
    assert (
        failed["attempts"] == MAX_ATTEMPTS and failed["last_error"] == "recorder: ConnectionError"
    )


def test_webhook_and_email_channels():
    posted = []
    transport = httpx.MockTransport(lambda request: posted.append(json.loads(request.content))
                                    or httpx.Response(200))  # fmt: skip
    WebhookChannel("https://hooks.example/x", transport=transport).send(
        {"kind": "anomaly", "subject": "S", "body": "B"}
    )
    assert posted == [{"text": "*S*\nB"}]
    with pytest.raises(ValueError):
        WebhookChannel("http://hooks.example/x")

    class SMTP:
        messages = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            pass

        def login(self, user, password):
            self.user = user

        def send_message(self, message):
            SMTP.messages.append(message)

    env = {"FINOPS_SMTP_HOST": "smtp.example", "FINOPS_NOTIFY_FROM": "bot@example.com",
           "FINOPS_NOTIFY_EMAILS": json.dumps({"*": ["finops@example.com"],
                                               "SMC-DATA": ["smc@example.com"]})}  # fmt: skip
    email = EmailChannel(env, smtp_factory=SMTP)
    email.send({"kind": "anomaly", "subject": "S", "body": "B", "department_code": "SMC-DATA"})
    assert SMTP.messages[0]["To"] == "finops@example.com, smc@example.com"
    assert email.recipients("RGH-CLIN") == ["finops@example.com"]
    assert [c.name for c in channels_from_env({})] == ["log"]
    assert isinstance(channels_from_env({})[0], LogChannel)


def test_a_raised_ticket_is_queued_by_the_review_step(gold_path):
    from finops_agent.identity.seed import CLOUD_ENGINEER
    from finops_agent.runtime.local import build_local_runtime

    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        token = runtime.token_for(CLOUD_ENGINEER)
        waiting = runtime.service.ask(token, "How can we save money on PRJ-0103?")
        runtime.service.review(token, waiting.thread_id, {"action": "submit"})
        (queued,) = runtime.store.notifications_list("pending")
        assert queued["kind"] == "ticket_raised" and "OPS-1" in queued["subject"]
        assert queued["department_code"] == "GRI-RSCH"
    assert notify_ticket_raised(object(), {"draft": {}}, "OPS-1") is False  # no outbox: skip
