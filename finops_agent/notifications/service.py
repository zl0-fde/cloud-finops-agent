"""Notifications: who hears about what, and how it reaches them.

What is notified (only by code, never by a model: there is no notification tool):

- ``anomaly``: a new cost anomaly (``finops_agent/anomalies``);
- ``data_late``: a source's cost data is behind its publication deadline;
- ``ticket_raised``: a reviewed proposal became a ticket and waits for approval.

How: every notification is first written to the ``notifications`` outbox, once
per event (``dedup_key``), inside the code path that found it. A separate job
(``python -m finops_agent.notifications dispatch``, every few minutes) sends what
is pending and retries a failed send up to ``MAX_ATTEMPTS`` times. A request to
the agent never waits on an e-mail server or a chat webhook, and a restart loses
nothing.

Channels, by environment variable:

- ``FINOPS_NOTIFY_WEBHOOK_URL``: every notification is POSTed as ``{"text": ...}``
  (the shape Slack and Microsoft Teams incoming webhooks accept); https only.
- ``FINOPS_SMTP_HOST`` (+ ``FINOPS_SMTP_PORT``, ``FINOPS_SMTP_USER``,
  ``FINOPS_SMTP_PASSWORD``, ``FINOPS_NOTIFY_FROM``) with ``FINOPS_NOTIFY_EMAILS``,
  a JSON map from department code to addresses, ``"*"`` for everything:
  ``{"*": ["finops@example.com"], "RGH-CLIN": ["rgh-it@example.com"]}``.
- Neither: notifications are logged and marked sent (development).

Content: amounts in a notification come from the same code-computed records as
everywhere else, with the link back to the app (``FINOPS_PUBLIC_URL``). No
question text, no answer text, no token.
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
from collections.abc import Mapping
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

MAX_ATTEMPTS = 5
_log = logging.getLogger("finops_agent.notifications")


class Channel(Protocol):
    name: str

    def send(self, notification: dict[str, Any]) -> None:
        """Deliver, or raise."""


class LogChannel:
    name = "log"

    def send(self, notification: dict[str, Any]) -> None:
        fields = {"kind": notification["kind"], "subject": notification["subject"]}
        _log.warning("notification (no channel configured)", extra=fields)


class WebhookChannel:
    name = "webhook"

    def __init__(self, url: str, *, transport: Any = None) -> None:
        if not url.startswith("https://"):
            raise ValueError("FINOPS_NOTIFY_WEBHOOK_URL must use https")
        self._url = url
        self._client = httpx.Client(timeout=10.0, transport=transport)

    def send(self, notification: dict[str, Any]) -> None:
        text = f"*{notification['subject']}*\n{notification['body']}"
        response = self._client.post(self._url, json={"text": text})
        if response.status_code >= 300:
            raise RuntimeError(f"webhook answered HTTP {response.status_code}")


class EmailChannel:
    name = "email"

    def __init__(self, env: Mapping[str, str], *, smtp_factory: Any = None) -> None:
        self._host = env["FINOPS_SMTP_HOST"]
        self._port = int(env.get("FINOPS_SMTP_PORT") or 587)
        self._user = env.get("FINOPS_SMTP_USER") or None
        self._password = env.get("FINOPS_SMTP_PASSWORD") or None
        self._sender = env.get("FINOPS_NOTIFY_FROM") or "finops-agent@localhost"
        self._routes: dict[str, list[str]] = json.loads(env.get("FINOPS_NOTIFY_EMAILS") or "{}")
        self._smtp_factory = smtp_factory or (
            lambda: smtplib.SMTP(self._host, self._port, timeout=15)
        )

    def recipients(self, department_code: str | None) -> list[str]:
        found = list(self._routes.get("*", []))
        if department_code:
            found += self._routes.get(department_code, [])
        return sorted(set(found))

    def send(self, notification: dict[str, Any]) -> None:
        to = self.recipients(notification.get("department_code"))
        if not to:
            return  # nobody subscribed to this department: nothing to send
        message = EmailMessage()
        message["Subject"] = notification["subject"]
        message["From"] = self._sender
        message["To"] = ", ".join(to)
        message.set_content(notification["body"])
        with self._smtp_factory() as smtp:
            smtp.starttls()
            if self._user:
                smtp.login(self._user, self._password or "")
            smtp.send_message(message)


def channels_from_env(env: Mapping[str, str] | None = None) -> list[Channel]:
    env = os.environ if env is None else env
    channels: list[Channel] = []
    if (env.get("FINOPS_NOTIFY_WEBHOOK_URL") or "").strip():
        channels.append(WebhookChannel(env["FINOPS_NOTIFY_WEBHOOK_URL"].strip()))
    if (env.get("FINOPS_SMTP_HOST") or "").strip():
        channels.append(EmailChannel(env))
    return channels or [LogChannel()]


def dispatch(store: Any, channels: list[Channel]) -> dict[str, int]:
    """Send what is pending. A notification counts as sent only if every channel took it."""
    counts = {"sent": 0, "retry": 0, "failed": 0}
    for item in store.pending_notifications(MAX_ATTEMPTS):
        error = None
        for channel in channels:
            try:
                channel.send(item)
            except Exception as exc:  # retried later; the message never holds a secret
                error = f"{channel.name}: {type(exc).__name__}"
                break
        store.mark_notification(item["id"], sent=error is None, error=error,
                                max_attempts=MAX_ATTEMPTS)  # fmt: skip
        if error is None:
            counts["sent"] += 1
        elif item["attempts"] + 1 >= MAX_ATTEMPTS:
            counts["failed"] += 1
        else:
            counts["retry"] += 1
    return counts


# -------------------------------------------------------------- what is notified


def _link(path: str) -> str:
    base = (os.environ.get("FINOPS_PUBLIC_URL") or "").rstrip("/")
    return f"{base}{path}" if base else path


def notify_new_anomalies(store: Any, anomaly_ids: list[str]) -> int:
    queued = 0
    wanted = set(anomaly_ids)
    for anomaly in store.anomalies("open"):
        if anomaly["anomaly_id"] not in wanted:
            continue
        what = anomaly["service"] or "all services"
        notes = anomaly["explanation"].get("notes") or []
        body = (
            f"{anomaly['project_id']} ({what}) cost {anomaly['currency']} {anomaly['actual']} "
            f"in {anomaly['period']}, {anomaly['currency']} {anomaly['increase']} "
            f"(+{anomaly['increase_pct']}%) above its baseline of {anomaly['currency']} "
            f"{anomaly['baseline']} (amortized basis)."
            + (f"\n{notes[0]}" if notes else "")
            + f"\nSee {_link('/')} (Anomalies)."
        )
        queued += store.enqueue_notification(
            dedup_key=f"anomaly:{anomaly['anomaly_id']}",
            kind="anomaly",
            department_code=anomaly.get("department_code"),
            subject=f"Cost anomaly: {anomaly['project_id']} {anomaly['period']}",
            body=body,
        )
    return queued


def notify_late_data(store: Any, freshness: list[dict[str, Any]]) -> int:
    queued = 0
    for row in freshness:
        if not row.get("stale"):
            continue
        queued += store.enqueue_notification(
            dedup_key=f"data_late:{row['provider']}:{row['expected_period']}",
            kind="data_late",
            subject=f"{row['provider']} cost data is late",
            body=(
                f"{row['provider']} has published up to {row['latest_period']}; "
                f"{row['expected_period']} was due. Answers say which month is the latest "
                "closed one until it arrives."
            ),
        )
    return queued


def notify_ingestion_failed(store: Any, report: Any) -> bool:
    """A billing month that failed its checks or reconciliation (finops_agent.ingestion)."""
    if not report.errors or not hasattr(store, "enqueue_notification"):
        return False
    lines = [f"- {issue.code}: {issue.detail}" for issue in report.errors[:10]]
    if len(report.errors) > 10:
        lines.append(f"- and {len(report.errors) - 10} more")
    return store.enqueue_notification(
        dedup_key=f"ingestion_failed:{report.batch_id}",
        kind="ingestion_failed",
        subject=f"{report.provider} {report.period} billing data was not loaded",
        body=(
            "The month stays unpublished, so answers keep using the previous closed month. "
            "Fix the export or the invoices and load it again.\n" + "\n".join(lines)
        ),
    )


def notify_ticket_raised(store: Any, proposal: dict[str, Any] | None, ticket_key: str) -> bool:
    # A store without an outbox (the optional DynamoDB adapter) does not notify; the
    # ticket itself is unaffected.
    if proposal is None or not hasattr(store, "enqueue_notification"):
        return False
    draft = proposal["draft"]
    return store.enqueue_notification(
        dedup_key=f"ticket:{proposal['proposal_id']}",
        kind="ticket_raised",
        department_code=draft.get("department_code"),
        subject=f"Proposal {proposal['proposal_id']} raised as {ticket_key}",
        body=(
            f"{draft.get('proposed_action')} on {draft.get('resource_id')} "
            f"({draft.get('project_id')}). Estimated net saving {draft.get('currency')} "
            f"{draft.get('estimated_net_monthly_saving')} a month, amortized basis. "
            f"Approval needed from: {', '.join(draft.get('approvers') or []) or 'see the ticket'}."
        ),
    )
