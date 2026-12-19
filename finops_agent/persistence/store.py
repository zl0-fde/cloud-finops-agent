"""Durable records: access grants, tasks, evidence, audit and proposals.

SQLite by default; any SQLAlchemy URL works, so the same tables run on the
PostgreSQL container of the personal edition or on RDS. LangGraph checkpoints
are stored separately by the checkpointer, and what is remembered about a user
across sessions (preferences, frequent topics) lives in the LangGraph Store,
see ``finops_agent/memory``.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

metadata = MetaData()

access_grants = Table(
    "access_grants",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("subject_type", String(8), nullable=False),  # "user" or "group"
    Column("subject", String(128), nullable=False, index=True),
    Column("role", String(32)),
    Column("all_data", Boolean, nullable=False, default=False),
    Column("department_codes", Text, nullable=False, default="[]"),
    Column("project_ids", Text, nullable=False, default="[]"),
)

# Until 2026-12 a user's default cost basis was kept in this table. It now lives
# with the rest of the user's preferences in the LangGraph Store; the table is
# only read once, by ``finops_agent.memory.migrate``, and then dropped.
LEGACY_USER_SETTINGS = "user_settings"

tasks = Table(
    "tasks",
    metadata,
    Column("request_id", String(64), primary_key=True),
    Column("thread_id", String(64), nullable=False, index=True),
    Column("user_id", String(128), nullable=False, index=True),
    Column("status", String(32), nullable=False),
    Column("intent", String(32)),
    # The project the question was resolved to, if any. Only the id: the daily
    # memory summary reads it to see which projects a user keeps asking about.
    Column("project_id", String(64)),
    Column("question", Text, nullable=False),
    Column("answer", Text),
    Column("versions", Text, nullable=False, default="{}"),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

evidence_refs = Table(
    "evidence_refs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("request_id", String(64), nullable=False, index=True),
    Column("kind", String(16), nullable=False),  # "fact" or "document"
    Column("ref_id", String(128), nullable=False),
    Column("detail", Text, nullable=False),
)

audit_events = Table(
    "audit_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("request_id", String(64), nullable=False, index=True),
    Column("occurred_at", String(40), nullable=False),
    Column("user_id", String(128), nullable=False),
    Column("actor", String(64), nullable=False),
    Column("event_type", String(64), nullable=False),
    Column("detail", Text, nullable=False),
    # Tamper evidence: hash = sha256(prev_hash + the event's canonical content).
    # See ``audit_chain.py``; events written before the chain existed have none.
    Column("prev_hash", String(64)),
    Column("hash", String(64)),
)

# Proposal drafts and their review history. The proposal id is stable for one
# recommendation, so a draft seen again in a later request is the same row.
proposals = Table(
    "proposals",
    metadata,
    Column("proposal_id", String(64), primary_key=True),
    Column("request_id", String(64), nullable=False, index=True),
    Column("thread_id", String(64), nullable=False),
    Column("user_id", String(128), nullable=False, index=True),
    Column("recommendation_id", String(64), nullable=False),
    Column("status", String(16), nullable=False),
    Column("draft", Text, nullable=False),
    Column("edits", Text, nullable=False, default="[]"),
    Column("ticket_key", String(32)),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

# Answers a person checks after the fact (finops_agent/evals/sampling.py).
quality_reviews = Table(
    "quality_reviews",
    metadata,
    Column("request_id", String(64), primary_key=True),
    Column("user_id", String(128), nullable=False),
    Column("reason", String(16), nullable=False),  # sample | high_risk
    Column("selected_on", String(10), nullable=False),
    Column("status", String(16), nullable=False, index=True),  # pending | correct | incorrect
    Column("reviewer", String(128)),
    Column("note", Text),
    Column("reviewed_at", String(40)),
)

# What a carried-out proposal actually saved (finops_agent/savings). Amounts are
# kept as decimal strings, as they came from the cost data, with their fact ids.
savings_realisation = Table(
    "savings_realisation",
    metadata,
    Column("proposal_id", String(64), primary_key=True),
    Column("project_id", String(64), nullable=False),
    Column("resource_id", String(128), nullable=False),
    Column("ticket_key", String(32)),
    # waiting_for_change | dropped | waiting_for_data | measured | no_data
    Column("status", String(24), nullable=False, index=True),
    Column("changed_on", String(10)),
    Column("baseline_period", String(7)),
    Column("measured_period", String(7)),
    Column("currency", String(3)),
    Column("estimated_monthly", String(32)),
    Column("baseline_cost", String(32)),
    Column("measured_cost", String(32)),
    Column("actual_monthly", String(32)),
    Column("realisation_pct", String(16)),
    Column("fact_ids", Text, nullable=False, default="[]"),
    Column("query_ids", Text, nullable=False, default="[]"),
    Column("note", Text),
    Column("updated_at", String(40), nullable=False),
)

# Cost anomalies (finops_agent/anomalies). Amounts are decimal strings from the cost
# data, with their fact ids; the explanation is the code-computed change breakdown.
cost_anomalies = Table(
    "cost_anomalies",
    metadata,
    Column("anomaly_id", String(160), primary_key=True),
    Column("project_id", String(64), nullable=False, index=True),
    Column("department_code", String(32)),
    Column("service", String(128)),  # None: the whole project
    Column("period", String(7), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("baseline", String(32), nullable=False),
    Column("actual", String(32), nullable=False),
    Column("increase", String(32), nullable=False),
    Column("increase_pct", String(16), nullable=False),
    Column("explanation", Text, nullable=False),  # JSON
    Column("fact_ids", Text, nullable=False, default="[]"),
    Column("query_ids", Text, nullable=False, default="[]"),
    Column("status", String(16), nullable=False, index=True),  # open | acknowledged
    Column("acknowledged_by", String(128)),
    Column("note", Text),
    Column("detected_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

# Notifications waiting to be sent, and what happened to them (finops_agent/notifications).
notifications = Table(
    "notifications",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("dedup_key", String(200), nullable=False, unique=True),
    Column("kind", String(32), nullable=False),
    Column("department_code", String(32)),
    Column("subject", String(200), nullable=False),
    Column("body", Text, nullable=False),
    Column("status", String(16), nullable=False, index=True),  # pending | sent | failed
    Column("attempts", Integer, nullable=False, default=0),
    Column("last_error", String(200)),
    Column("created_at", String(40), nullable=False),
    Column("sent_at", String(40)),
)

# Model use per user per day (UTC), for the daily token budget. Counts only.
user_daily_usage = Table(
    "user_daily_usage",
    metadata,
    Column("user_id", String(128), primary_key=True),
    Column("day", String(10), primary_key=True),  # YYYY-MM-DD, UTC
    Column("requests", Integer, nullable=False, default=0),
    Column("input_tokens", Integer, nullable=False, default=0),
    Column("output_tokens", Integer, nullable=False, default=0),
)

# Charts read from documents that code could not verify: they stay out of the
# index until a person approves them (finops_agent/retrieval_service/charts.py).
chart_reviews = Table(
    "chart_reviews",
    metadata,
    Column("chart_id", String(160), primary_key=True),
    Column("document_id", String(64), nullable=False, index=True),
    Column("version", String(32), nullable=False),
    Column("page", Integer, nullable=False),
    Column("status", String(16), nullable=False),  # needs_review | approved | rejected
    Column("description", Text),
    Column("reasons", Text, nullable=False, default="[]"),
    Column("reader", String(120), nullable=False, default=""),
    Column("reviewed_by", String(128)),
    Column("note", Text),
    Column("updated_at", String(40), nullable=False),
)

_AUDIT_LOCK = 0x415544495443  # "AUDITC"

_SENSITIVE_KEY = re.compile(r"token|authorization|secret|password|api[_-]?key|credential", re.I)
_REDACTED = "[redacted]"


def redact(value: Any) -> Any:
    """Drop secret-looking fields before anything is written to audit or logs."""
    if isinstance(value, dict):
        return {
            key: _REDACTED if _SENSITIVE_KEY.search(str(key)) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def create_store_engine(url: str | Path | None = None) -> Engine:
    """An engine for ``url``; in-memory SQLite when none is given."""
    if url is None:
        return create_engine(
            "sqlite://",
            future=True,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    address = str(url)
    if "://" not in address:
        Path(address).parent.mkdir(parents=True, exist_ok=True)
        address = f"sqlite:///{Path(address).as_posix()}"
    if address.startswith("sqlite"):
        return create_engine(address, future=True, connect_args={"check_same_thread": False})
    # pool_pre_ping: a connection the database closed while the service was idle
    # (a restarted Postgres container) is replaced instead of failing a request.
    return create_engine(sqlalchemy_url(address), future=True, pool_pre_ping=True)


def sqlalchemy_url(url: str) -> str:
    """A PostgreSQL URL in the form SQLAlchemy needs for the psycopg 3 driver.

    One URL is given for the whole service (``postgresql://user@host/db``); the
    checkpointer and the memory store use it as is, SQLAlchemy needs the driver named.
    """
    for scheme in ("postgresql://", "postgres://"):
        if url.startswith(scheme):
            return "postgresql+psycopg://" + url[len(scheme) :]
    return url


def is_postgres_url(url: str | Path | None) -> bool:
    return str(url or "").startswith(("postgresql://", "postgres://", "postgresql+"))


class Store:
    def __init__(self, engine: Engine | None = None) -> None:
        self.engine = engine or create_store_engine()
        # The schema is owned by the migrations, not by create_all: an existing
        # database is upgraded in place, a new one is built step by step.
        from finops_agent.persistence.migrate import upgrade

        upgrade(self.engine)

    # ------------------------------------------------------------------ access

    def grant(
        self,
        subject_type: str,
        subject: str,
        *,
        role: str | None = None,
        all_data: bool = False,
        department_codes: tuple[str, ...] = (),
        project_ids: tuple[str, ...] = (),
    ) -> None:
        """Add a grant. Adding the same grant again changes nothing.

        The demo grants are seeded at every start-up; on a database that outlives
        the process (a file, Postgres) they would otherwise pile up, one copy per start.
        """
        if subject_type not in ("user", "group"):
            raise ValueError("subject_type must be 'user' or 'group'")
        values = {
            "subject_type": subject_type,
            "subject": subject,
            "role": role,
            "all_data": all_data,
            "department_codes": json.dumps(list(department_codes)),
            "project_ids": json.dumps(list(project_ids)),
        }
        with self.engine.begin() as connection:
            same = select(access_grants.c.id).where(
                access_grants.c.subject_type == subject_type,
                access_grants.c.subject == subject,
                access_grants.c.role.is_(None) if role is None else access_grants.c.role == role,
                access_grants.c.all_data == all_data,
                access_grants.c.department_codes == values["department_codes"],
                access_grants.c.project_ids == values["project_ids"],
            )
            if connection.execute(same).first() is None:
                connection.execute(access_grants.insert().values(**values))

    def revoke(self, subject_type: str, subject: str) -> int:
        """Remove every grant of one user or group. Returns how many were removed."""
        if subject_type not in ("user", "group"):
            raise ValueError("subject_type must be 'user' or 'group'")
        with self.engine.begin() as connection:
            result = connection.execute(
                access_grants.delete().where(
                    access_grants.c.subject_type == subject_type,
                    access_grants.c.subject == subject,
                )
            )
        return int(result.rowcount or 0)

    def grants_for(self, user_id: str, groups: tuple[str, ...]) -> list[dict[str, Any]]:
        subjects = [("user", user_id), *(("group", group) for group in groups)]
        rows: list[dict[str, Any]] = []
        with self.engine.connect() as connection:
            for subject_type, subject in subjects:
                query = select(access_grants).where(
                    access_grants.c.subject_type == subject_type,
                    access_grants.c.subject == subject,
                )
                for row in connection.execute(query).mappings():
                    rows.append(
                        {
                            "subject_type": row["subject_type"],
                            "role": row["role"],
                            "all_data": bool(row["all_data"]),
                            "department_codes": tuple(json.loads(row["department_codes"])),
                            "project_ids": tuple(json.loads(row["project_ids"])),
                        }
                    )
        return rows

    # ------------------------------------------------------------------- tasks

    def save_task(
        self,
        *,
        request_id: str,
        thread_id: str,
        user_id: str,
        status: str,
        question: str,
        intent: str | None = None,
        answer: str | None = None,
        versions: dict[str, Any] | None = None,
        project_id: str | None = None,
    ) -> None:
        now = _now()
        with self.engine.begin() as connection:
            existing = connection.execute(
                select(tasks.c.created_at).where(tasks.c.request_id == request_id)
            ).scalar_one_or_none()
            values = {
                "thread_id": thread_id,
                "user_id": user_id,
                "status": status,
                "intent": intent,
                "project_id": project_id,
                "question": question,
                "answer": answer,
                "versions": json.dumps(versions or {}, sort_keys=True),
                "updated_at": now,
            }
            if existing is None:
                connection.execute(
                    tasks.insert().values(request_id=request_id, created_at=now, **values)
                )
            else:
                connection.execute(
                    tasks.update().where(tasks.c.request_id == request_id).values(**values)
                )

    def get_task(self, request_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            row = (
                connection.execute(select(tasks).where(tasks.c.request_id == request_id))
                .mappings()
                .first()
            )
        if row is None:
            return None
        task = dict(row)
        task["versions"] = json.loads(task["versions"])
        return task

    def latest_task_for_thread(self, thread_id: str) -> dict[str, Any] | None:
        query = (
            select(tasks.c.request_id)
            .where(tasks.c.thread_id == thread_id)
            .order_by(tasks.c.created_at.desc(), tasks.c.request_id.desc())
        )
        with self.engine.connect() as connection:
            request_id = connection.execute(query).scalars().first()
        return self.get_task(request_id) if request_id else None

    def questions_since(self, since: str, until: str | None = None) -> dict[str, list[dict]]:
        """Each user's questions created in ``[since, until)``, oldest first.

        ``since`` and ``until`` are ISO timestamps in UTC, compared as text with
        ``created_at`` (written in the same format). Only what the daily memory
        summary needs is returned: the redacted question, its intent, the project
        it was resolved to and when it was asked. Never an answer or an amount.
        """
        query = select(
            tasks.c.user_id,
            tasks.c.question,
            tasks.c.intent,
            tasks.c.project_id,
            tasks.c.created_at,
        ).where(tasks.c.created_at >= since)
        if until is not None:
            query = query.where(tasks.c.created_at < until)
        by_user: dict[str, list[dict]] = {}
        with self.engine.connect() as connection:
            rows = connection.execute(query.order_by(tasks.c.created_at, tasks.c.request_id))
            for row in rows.mappings():
                by_user.setdefault(row["user_id"], []).append(
                    {
                        "question": row["question"],
                        "intent": row["intent"],
                        "project_id": row["project_id"],
                        "asked_at": row["created_at"],
                    }
                )
        return by_user

    # ---------------------------------------------------------------- evidence

    def save_evidence(self, request_id: str, kind: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        with self.engine.begin() as connection:
            connection.execute(
                evidence_refs.delete().where(
                    evidence_refs.c.request_id == request_id, evidence_refs.c.kind == kind
                )
            )
            connection.execute(
                evidence_refs.insert(),
                [
                    {
                        "request_id": request_id,
                        "kind": kind,
                        "ref_id": str(item.get("fact_id") or item.get("ref_id") or ""),
                        "detail": json.dumps(item, sort_keys=True, default=str),
                    }
                    for item in items
                ],
            )

    def evidence_for(self, request_id: str) -> list[dict[str, Any]]:
        query = (
            select(evidence_refs)
            .where(evidence_refs.c.request_id == request_id)
            .order_by(evidence_refs.c.id)
        )
        with self.engine.connect() as connection:
            return [
                {"kind": row["kind"], "ref_id": row["ref_id"], **json.loads(row["detail"])}
                for row in connection.execute(query).mappings()
            ]

    # ------------------------------------------------------------------- audit

    def audit(
        self,
        request_id: str,
        user_id: str,
        actor: str,
        event_type: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        from finops_agent.persistence.audit_chain import event_hash

        event = {
            "request_id": request_id,
            "occurred_at": _now(),
            "user_id": user_id,
            "actor": actor,
            "event_type": event_type,
            "detail": json.dumps(redact(detail or {}), sort_keys=True, default=str),
        }
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                # One writer at a time extends the chain, across every worker.
                connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _AUDIT_LOCK})
            previous = connection.execute(
                select(audit_events.c.hash).order_by(audit_events.c.id.desc()).limit(1)
            ).scalar_one_or_none()
            connection.execute(
                audit_events.insert().values(
                    **event, prev_hash=previous, hash=event_hash(previous, event)
                )
            )

    def audit_for(self, request_id: str) -> list[dict[str, Any]]:
        query = (
            select(audit_events)
            .where(audit_events.c.request_id == request_id)
            .order_by(audit_events.c.id)
        )
        with self.engine.connect() as connection:
            return [
                {
                    "occurred_at": row["occurred_at"],
                    "user_id": row["user_id"],
                    "actor": row["actor"],
                    "event_type": row["event_type"],
                    "detail": json.loads(row["detail"]),
                }
                for row in connection.execute(query).mappings()
            ]

    # ---------------------------------------------------------------- proposals

    def save_proposal(
        self, draft: dict[str, Any], *, request_id: str, thread_id: str, user_id: str
    ) -> dict[str, Any]:
        """Store a new draft. A proposal already submitted keeps its status and ticket."""
        now = _now()
        with self.engine.begin() as connection:
            existing = (
                connection.execute(
                    select(proposals).where(proposals.c.proposal_id == draft["proposal_id"])
                )
                .mappings()
                .first()
            )
            if existing is None:
                connection.execute(
                    proposals.insert().values(
                        proposal_id=draft["proposal_id"],
                        request_id=request_id,
                        thread_id=thread_id,
                        user_id=user_id,
                        recommendation_id=draft["recommendation_id"],
                        status="draft",
                        draft=json.dumps(draft, sort_keys=True),
                        edits="[]",
                        created_at=now,
                        updated_at=now,
                    )
                )
            elif existing["status"] in ("draft", "discarded", "failed"):
                connection.execute(
                    proposals.update()
                    .where(proposals.c.proposal_id == draft["proposal_id"])
                    .values(
                        request_id=request_id,
                        thread_id=thread_id,
                        user_id=user_id,
                        status="draft",
                        draft=json.dumps(draft, sort_keys=True),
                        updated_at=now,
                    )
                )
        stored = self.get_proposal(draft["proposal_id"])
        assert stored is not None
        return stored

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            row = (
                connection.execute(select(proposals).where(proposals.c.proposal_id == proposal_id))
                .mappings()
                .first()
            )
        if row is None:
            return None
        return {
            **dict(row),
            "draft": json.loads(row["draft"]),
            "edits": json.loads(row["edits"]),
        }

    def update_proposal(
        self,
        proposal_id: str,
        *,
        status: str | None = None,
        ticket_key: str | None = None,
        draft: dict[str, Any] | None = None,
        edit: dict[str, Any] | None = None,
    ) -> None:
        current = self.get_proposal(proposal_id)
        if current is None:
            raise KeyError(proposal_id)
        values: dict[str, Any] = {"updated_at": _now()}
        if status:
            values["status"] = status
        if ticket_key:
            values["ticket_key"] = ticket_key
        if draft is not None:
            values["draft"] = json.dumps(draft, sort_keys=True)
        if edit is not None:
            values["edits"] = json.dumps([*current["edits"], {"at": _now(), **redact(edit)}])
        with self.engine.begin() as connection:
            connection.execute(
                proposals.update().where(proposals.c.proposal_id == proposal_id).values(**values)
            )

    def proposals_for(self, request_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            ids = (
                connection.execute(
                    select(proposals.c.proposal_id)
                    .where(proposals.c.request_id == request_id)
                    .order_by(proposals.c.proposal_id)
                )
                .scalars()
                .all()
            )
        return [proposal for proposal in map(self.get_proposal, ids) if proposal]

    # ------------------------------------------------------------ chart reviews

    def queue_chart(
        self,
        *,
        chart_id: str,
        document_id: str,
        version: str,
        page: int,
        description: dict[str, Any] | None,
        reasons: list[str],
        reader: str,
    ) -> None:
        """Put a chart in front of a person. A decision already taken is kept."""
        with self.engine.begin() as connection:
            existing = connection.execute(
                select(chart_reviews.c.status).where(chart_reviews.c.chart_id == chart_id)
            ).scalar_one_or_none()
            if existing in ("approved", "rejected"):
                return
            values = {
                "document_id": document_id,
                "version": version,
                "page": page,
                "status": "needs_review",
                "description": json.dumps(description) if description is not None else None,
                "reasons": json.dumps(reasons),
                "reader": reader,
                "updated_at": _now(),
            }
            if existing is None:
                connection.execute(chart_reviews.insert().values(chart_id=chart_id, **values))
            else:
                connection.execute(
                    chart_reviews.update()
                    .where(chart_reviews.c.chart_id == chart_id)
                    .values(**values)
                )

    def chart_reviews(self, status: str | None = None) -> list[dict[str, Any]]:
        query = select(chart_reviews).order_by(chart_reviews.c.document_id, chart_reviews.c.page)
        if status:
            query = query.where(chart_reviews.c.status == status)
        with self.engine.connect() as connection:
            return [
                {
                    **dict(row),
                    "description": json.loads(row["description"]) if row["description"] else None,
                    "reasons": json.loads(row["reasons"]),
                }
                for row in connection.execute(query).mappings()
            ]

    def decide_chart(
        self, chart_id: str, *, approve: bool, reviewer: str, note: str = ""
    ) -> dict[str, Any]:
        """Approve or reject a queued chart. A chart without a readable description
        cannot be approved: there is nothing checked to index."""
        with self.engine.begin() as connection:
            row = (
                connection.execute(
                    select(chart_reviews).where(chart_reviews.c.chart_id == chart_id)
                )
                .mappings()
                .first()
            )
            if row is None:
                raise KeyError(chart_id)
            if approve and not row["description"]:
                raise ValueError("This chart has no readable description to approve")
            connection.execute(
                chart_reviews.update()
                .where(chart_reviews.c.chart_id == chart_id)
                .values(
                    status="approved" if approve else "rejected",
                    reviewed_by=reviewer,
                    note=note or None,
                    updated_at=_now(),
                )
            )
        (decided,) = [item for item in self.chart_reviews() if item["chart_id"] == chart_id]
        return decided

    # ------------------------------------------------------------- daily usage

    def add_usage(
        self, user_id: str, day: str, *, requests: int = 0, input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:  # fmt: skip
        """Add to one user's counters for one day. Safe when two workers add at once."""
        from sqlalchemy.exc import IntegrityError

        key = (user_daily_usage.c.user_id == user_id) & (user_daily_usage.c.day == day)
        increment = {
            "requests": user_daily_usage.c.requests + requests,
            "input_tokens": user_daily_usage.c.input_tokens + input_tokens,
            "output_tokens": user_daily_usage.c.output_tokens + output_tokens,
        }
        for _ in range(2):
            with self.engine.begin() as connection:
                if connection.execute(
                    user_daily_usage.update().where(key).values(**increment)
                ).rowcount:
                    return
                try:
                    with connection.begin_nested():
                        connection.execute(
                            user_daily_usage.insert().values(
                                user_id=user_id,
                                day=day,
                                requests=requests,
                                input_tokens=input_tokens,
                                output_tokens=output_tokens,
                            )  # fmt: skip
                        )
                    return
                except IntegrityError:
                    pass  # another worker inserted the row first: add to it instead

    def usage_on(self, user_id: str, day: str) -> dict[str, int]:
        query = select(user_daily_usage).where(
            (user_daily_usage.c.user_id == user_id) & (user_daily_usage.c.day == day)
        )
        with self.engine.connect() as connection:
            row = connection.execute(query).mappings().first()
        if row is None:
            return {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        return {key: int(row[key]) for key in ("requests", "input_tokens", "output_tokens")}

    # ---------------------------------------------------------- quality review

    def tasks_between(self, since: str, until: str) -> list[dict[str, Any]]:
        """Finished tasks created in ``[since, until)``: ids, status and intent only."""
        query = (
            select(tasks.c.request_id, tasks.c.user_id, tasks.c.status, tasks.c.intent)
            .where(tasks.c.created_at >= since, tasks.c.created_at < until)
            .order_by(tasks.c.created_at)
        )
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(query).mappings()]

    def proposals_between(self, since: str, until: str) -> list[dict[str, Any]]:
        query = select(proposals.c.proposal_id).where(
            proposals.c.created_at >= since, proposals.c.created_at < until
        )
        with self.engine.connect() as connection:
            ids = connection.execute(query).scalars().all()
        return [proposal for proposal in map(self.get_proposal, ids) if proposal]

    def queue_review(self, request_id: str, user_id: str, reason: str, day: str) -> bool:
        """Put an answer in the review queue once. Returns False if it is already there."""
        from sqlalchemy.exc import IntegrityError

        try:
            with self.engine.begin() as connection:
                connection.execute(
                    quality_reviews.insert().values(
                        request_id=request_id,
                        user_id=user_id,
                        reason=reason,
                        selected_on=day,
                        status="pending",
                    )  # fmt: skip
                )
        except IntegrityError:
            return False
        return True

    def reviews(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        query = select(quality_reviews).order_by(
            quality_reviews.c.selected_on.desc(), quality_reviews.c.request_id
        )
        if status:
            query = query.where(quality_reviews.c.status == status)
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(query.limit(limit)).mappings()]

    def decide_review(self, request_id: str, *, correct: bool, reviewer: str, note: str) -> None:
        with self.engine.begin() as connection:
            result = connection.execute(
                quality_reviews.update()
                .where(quality_reviews.c.request_id == request_id)
                .values(
                    status="correct" if correct else "incorrect",
                    reviewer=reviewer,
                    note=note or None,
                    reviewed_at=_now(),
                )
            )
        if not result.rowcount:
            raise KeyError(request_id)

    # ---------------------------------------------------- savings realisation

    def submitted_proposals(self) -> list[dict[str, Any]]:
        """Proposals a person submitted (a ticket was raised for them)."""
        with self.engine.connect() as connection:
            ids = (
                connection.execute(
                    select(proposals.c.proposal_id)
                    .where(proposals.c.status == "submitted")
                    .order_by(proposals.c.proposal_id)
                )
                .scalars()
                .all()
            )
        return [proposal for proposal in map(self.get_proposal, ids) if proposal]

    def save_realisation(self, record: dict[str, Any]) -> None:
        values = {
            **record,
            "fact_ids": json.dumps(record.get("fact_ids", [])),
            "query_ids": json.dumps(record.get("query_ids", [])),
            "updated_at": _now(),
        }
        with self.engine.begin() as connection:
            exists = connection.execute(
                select(savings_realisation.c.proposal_id).where(
                    savings_realisation.c.proposal_id == record["proposal_id"]
                )
            ).first()
            if exists:
                connection.execute(
                    savings_realisation.update()
                    .where(savings_realisation.c.proposal_id == record["proposal_id"])
                    .values(**values)
                )
            else:
                connection.execute(savings_realisation.insert().values(**values))

    def realisations(self, status: str | None = None) -> list[dict[str, Any]]:
        query = select(savings_realisation).order_by(savings_realisation.c.proposal_id)
        if status:
            query = query.where(savings_realisation.c.status == status)
        with self.engine.connect() as connection:
            return [
                {
                    **dict(row),
                    "fact_ids": json.loads(row["fact_ids"]),
                    "query_ids": json.loads(row["query_ids"]),
                }
                for row in connection.execute(query).mappings()
            ]

    # ----------------------------------------------------------- cost anomalies

    def save_anomaly(self, record: dict[str, Any]) -> bool:
        """Store a newly found anomaly. Returns False if it was already known
        (an anomaly keeps the status a person gave it)."""
        from sqlalchemy.exc import IntegrityError

        now = _now()
        values = {
            **record,
            "explanation": json.dumps(record["explanation"], sort_keys=True, default=str),
            "fact_ids": json.dumps(record.get("fact_ids", [])),
            "query_ids": json.dumps(record.get("query_ids", [])),
            "status": "open",
            "detected_at": now,
            "updated_at": now,
        }
        try:
            with self.engine.begin() as connection:
                connection.execute(cost_anomalies.insert().values(**values))
        except IntegrityError:
            return False
        return True

    def anomalies(self, status: str | None = None) -> list[dict[str, Any]]:
        query = select(cost_anomalies).order_by(
            cost_anomalies.c.period.desc(), cost_anomalies.c.anomaly_id
        )
        if status:
            query = query.where(cost_anomalies.c.status == status)
        with self.engine.connect() as connection:
            return [
                {
                    **dict(row),
                    "explanation": json.loads(row["explanation"]),
                    "fact_ids": json.loads(row["fact_ids"]),
                    "query_ids": json.loads(row["query_ids"]),
                }
                for row in connection.execute(query).mappings()
            ]

    def acknowledge_anomaly(self, anomaly_id: str, user_id: str, note: str = "") -> None:
        with self.engine.begin() as connection:
            result = connection.execute(
                cost_anomalies.update()
                .where(cost_anomalies.c.anomaly_id == anomaly_id)
                .values(status="acknowledged", acknowledged_by=user_id, note=note or None,
                        updated_at=_now())
            )  # fmt: skip
        if not result.rowcount:
            raise KeyError(anomaly_id)

    # ------------------------------------------------------------ notifications

    def enqueue_notification(
        self, *, dedup_key: str, kind: str, subject: str, body: str,
        department_code: str | None = None,
    ) -> bool:  # fmt: skip
        """Queue a notification once per ``dedup_key``. Returns False if already queued."""
        from sqlalchemy.exc import IntegrityError

        try:
            with self.engine.begin() as connection:
                connection.execute(
                    notifications.insert().values(
                        dedup_key=dedup_key,
                        kind=kind,
                        department_code=department_code,
                        subject=subject[:200],
                        body=body,
                        status="pending",
                        attempts=0,
                        created_at=_now(),
                    )  # fmt: skip
                )
        except IntegrityError:
            return False
        return True

    def pending_notifications(self, max_attempts: int, limit: int = 100) -> list[dict[str, Any]]:
        query = (
            select(notifications)
            .where(notifications.c.status == "pending", notifications.c.attempts < max_attempts)
            .order_by(notifications.c.id)
            .limit(limit)
        )
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(query).mappings()]

    def mark_notification(
        self, notification_id: int, *, sent: bool, error: str | None = None,
        max_attempts: int = 5,
    ) -> None:  # fmt: skip
        with self.engine.begin() as connection:
            row = connection.execute(
                select(notifications.c.attempts).where(notifications.c.id == notification_id)
            ).scalar_one()
            attempts = row + 1
            status = "sent" if sent else ("failed" if attempts >= max_attempts else "pending")
            connection.execute(
                notifications.update()
                .where(notifications.c.id == notification_id)
                .values(status=status, attempts=attempts, last_error=(error or "")[:200] or None,
                        sent_at=_now() if sent else None)
            )  # fmt: skip

    def notifications_list(self, status: str | None = None) -> list[dict[str, Any]]:
        query = select(notifications).order_by(notifications.c.id)
        if status:
            query = query.where(notifications.c.status == status)
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(query).mappings()]
