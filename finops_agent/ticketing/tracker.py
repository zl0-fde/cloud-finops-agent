"""The fake ticketing system's own storage. It is a separate system from the agent store."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Column, Integer, MetaData, String, Table, Text, create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

PROJECT_KEY = "OPS"

_metadata = MetaData()
tickets = Table(
    "tickets",
    _metadata,
    Column("number", Integer, primary_key=True, autoincrement=True),
    Column("proposal_id", String(64), nullable=False, unique=True),
    Column("project_id", String(64), nullable=False),
    Column("summary", String(255), nullable=False),
    Column("description", Text, nullable=False),
    Column("assignee", String(255), nullable=False),
    Column("reporter", String(128), nullable=False),
    Column("status", String(32), nullable=False),
    Column("created_at", String(40), nullable=False),
    # The day the change was carried out (the ticket was resolved as done).
    Column("resolved_on", String(10)),
)


@dataclass(frozen=True)
class Ticket:
    key: str
    proposal_id: str
    project_id: str
    summary: str
    description: str
    assignee: str
    reporter: str
    status: str
    resolved_on: str | None = None


def _ticket(row: Any) -> Ticket:
    return Ticket(
        key=f"{PROJECT_KEY}-{row.number}",
        proposal_id=row.proposal_id,
        project_id=row.project_id,
        summary=row.summary,
        description=row.description,
        assignee=row.assignee,
        reporter=row.reporter,
        status=row.status,
        resolved_on=row.resolved_on,
    )


FAULTS = ("throttled", "timeout_before_commit", "timeout_after_commit")


class TicketTracker:
    def __init__(self, engine: Engine | None = None) -> None:
        self.engine = engine or create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        _metadata.create_all(self.engine)
        self._lock = threading.Lock()
        self._faults: list[str] = []
        self.write_attempts = 0  # create_ticket calls that reached this system

    # Fault injection for tests and the evaluation: the fake ticketing system can
    # throttle, or time out before or after it has stored the ticket.
    def inject_fault(self, fault: str, times: int = 1) -> None:
        if fault not in FAULTS:
            raise ValueError(f"Unknown ticketing fault {fault!r}; expected one of {FAULTS}")
        with self._lock:
            self._faults.extend([fault] * times)

    def next_fault(self) -> str | None:
        with self._lock:
            self.write_attempts += 1
            return self._faults.pop(0) if self._faults else None

    def create_or_get(
        self,
        *,
        proposal_id: str,
        project_id: str,
        summary: str,
        description: dict[str, Any],
        assignee: str,
        reporter: str,
    ) -> tuple[Ticket, bool]:
        """Create the ticket for a proposal, or return the one that already exists.

        Returns the ticket and whether it was created now. The unique proposal id
        makes this safe to call again after a timeout.
        """
        with self._lock:
            existing = self.by_proposal(proposal_id)
            if existing:
                return existing, False
            try:
                with self.engine.begin() as connection:
                    connection.execute(
                        tickets.insert().values(
                            proposal_id=proposal_id,
                            project_id=project_id,
                            summary=summary,
                            description=json.dumps(description, sort_keys=True),
                            assignee=assignee,
                            reporter=reporter,
                            status="Open",
                            created_at=datetime.now(UTC).isoformat(),
                        )
                    )
            except IntegrityError:
                pass  # created by a concurrent call: return that one
            ticket = self.by_proposal(proposal_id)
            assert ticket is not None
            return ticket, existing is None

    def by_proposal(self, proposal_id: str) -> Ticket | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(tickets).where(tickets.c.proposal_id == proposal_id)
            ).first()
        return _ticket(row) if row else None

    def all(self) -> list[Ticket]:
        with self.engine.connect() as connection:
            rows = connection.execute(select(tickets).order_by(tickets.c.number)).all()
        return [_ticket(row) for row in rows]

    # -------------------------------------------------- the change being made

    def resolve(self, proposal_id: str, on: str, status: str = "Done") -> Ticket:
        """Record that the change was carried out (``Done``) or dropped (``Won't Do``)."""
        if status not in ("Done", "Won't Do"):
            raise ValueError("status must be 'Done' or \"Won't Do\"")
        with self._lock, self.engine.begin() as connection:
            result = connection.execute(
                tickets.update()
                .where(tickets.c.proposal_id == proposal_id)
                .values(status=status, resolved_on=on)
            )
        if not result.rowcount:
            raise KeyError(proposal_id)
        ticket = self.by_proposal(proposal_id)
        assert ticket is not None
        return ticket

    def resolution(self, proposal_id: str) -> tuple[str, str | None] | None:
        """``(status, resolved_on)`` of the proposal's ticket, or None if there is none."""
        ticket = self.by_proposal(proposal_id)
        return (ticket.status, ticket.resolved_on) if ticket else None
