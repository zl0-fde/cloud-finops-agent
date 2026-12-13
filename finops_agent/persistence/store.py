"""Durable records: access grants, user settings, tasks, evidence, audit and proposals.

SQLite by default; any SQLAlchemy URL works, so the same tables run on the
local PostgreSQL service or on RDS. LangGraph checkpoints are stored separately
by the checkpointer.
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

user_settings = Table(
    "user_settings",
    metadata,
    Column("user_id", String(128), primary_key=True),
    Column("default_cost_basis", String(32)),
)

tasks = Table(
    "tasks",
    metadata,
    Column("request_id", String(64), primary_key=True),
    Column("thread_id", String(64), nullable=False, index=True),
    Column("user_id", String(128), nullable=False, index=True),
    Column("status", String(32), nullable=False),
    Column("intent", String(32)),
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
    text = str(url)
    if "://" not in text:
        Path(text).parent.mkdir(parents=True, exist_ok=True)
        text = f"sqlite:///{Path(text).as_posix()}"
    if text.startswith("sqlite"):
        return create_engine(text, future=True, connect_args={"check_same_thread": False})
    return create_engine(text, future=True)


class Store:
    def __init__(self, engine: Engine | None = None) -> None:
        self.engine = engine or create_store_engine()
        metadata.create_all(self.engine)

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
        if subject_type not in ("user", "group"):
            raise ValueError("subject_type must be 'user' or 'group'")
        with self.engine.begin() as connection:
            connection.execute(
                access_grants.insert().values(
                    subject_type=subject_type,
                    subject=subject,
                    role=role,
                    all_data=all_data,
                    department_codes=json.dumps(list(department_codes)),
                    project_ids=json.dumps(list(project_ids)),
                )
            )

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

    def set_default_cost_basis(self, user_id: str, cost_basis: str | None) -> None:
        with self.engine.begin() as connection:
            connection.execute(user_settings.delete().where(user_settings.c.user_id == user_id))
            connection.execute(
                user_settings.insert().values(user_id=user_id, default_cost_basis=cost_basis)
            )

    def default_cost_basis(self, user_id: str) -> str | None:
        query = select(user_settings.c.default_cost_basis).where(user_settings.c.user_id == user_id)
        with self.engine.connect() as connection:
            return connection.execute(query).scalar_one_or_none()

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
        with self.engine.begin() as connection:
            connection.execute(
                audit_events.insert().values(
                    request_id=request_id,
                    occurred_at=_now(),
                    user_id=user_id,
                    actor=actor,
                    event_type=event_type,
                    detail=json.dumps(redact(detail or {}), sort_keys=True, default=str),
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
