"""The same records as ``Store``, kept in one DynamoDB table.

Why: on AgentCore Runtime each session is a microVM; an in-memory SQLite store
loses proposals, tasks and audit events when the VM goes away, and a proposal
waiting for review then cannot be submitted (KeyError in update_proposal). The
original project keeps these records in RDS Postgres (``Store`` with a
PostgreSQL URL); this adapter is the serverless option the rebuild uses, so the
Runtime needs no VPC and reaches the table with its IAM role only.

``DynamoStore`` has the same methods and return shapes as ``Store``. Its logic runs
on a small key-value interface (``KeyValue``): ``DynamoKV`` is the real table,
``MemoryKV`` the in-process stand-in for tests.

Single-table layout (``pk`` / ``sk``, one index ``gsi1`` on ``gsi1pk`` / ``gsi1sk``):

- grant:    pk GRANT#<type>#<subject>, sk <sha of the grant>
- setting:  pk USER#<user_id>,         sk SETTINGS
- task:     pk TASK#<request_id>,      sk TASK;     gsi1 THREAD#<thread> / <created>#<id>
- evidence: pk REQ#<request_id>,       sk EVIDENCE#<seq>
- audit:    pk REQ#<request_id>,       sk AUDIT#<seq>
- proposal: pk PROPOSAL#<id>,          sk PROPOSAL; gsi1 PROPREQ#<request_id> / <id>

Grants are keyed by their content, so seeding the same grants on every cold
start overwrites instead of piling up duplicates. ``<seq>`` is a nanosecond
timestamp plus a counter, which keeps insertion order like the SQL ids do.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import threading
import time
from collections.abc import Iterable
from typing import Any, Protocol

from finops_agent.persistence.store import _now, redact

TABLE_ENV = "FINOPS_DYNAMODB_TABLE"


class KeyValue(Protocol):
    def put(self, item: dict[str, Any]) -> None: ...

    def get(self, pk: str, sk: str) -> dict[str, Any] | None: ...

    def query(self, pk: str, sk_prefix: str = "") -> list[dict[str, Any]]: ...

    def query_index(self, gsi1pk: str) -> list[dict[str, Any]]: ...

    def delete(self, pk: str, sk: str) -> None: ...


class MemoryKV:
    """In-process ``KeyValue`` for tests; sorted like DynamoDB (by sk, then gsi1sk)."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()

    def put(self, item: dict[str, Any]) -> None:
        with self._lock:
            self.items[(item["pk"], item["sk"])] = json.loads(json.dumps(item))

    def get(self, pk: str, sk: str) -> dict[str, Any] | None:
        item = self.items.get((pk, sk))
        return json.loads(json.dumps(item)) if item else None

    def query(self, pk: str, sk_prefix: str = "") -> list[dict[str, Any]]:
        found = [item for (p, s), item in self.items.items() if p == pk and s.startswith(sk_prefix)]
        return [json.loads(json.dumps(i)) for i in sorted(found, key=lambda i: i["sk"])]

    def query_index(self, gsi1pk: str) -> list[dict[str, Any]]:
        found = [item for item in self.items.values() if item.get("gsi1pk") == gsi1pk]
        return [json.loads(json.dumps(i)) for i in sorted(found, key=lambda i: i["gsi1sk"])]

    def delete(self, pk: str, sk: str) -> None:
        with self._lock:
            self.items.pop((pk, sk), None)


class DynamoKV:
    """``KeyValue`` on a DynamoDB table (pk/sk strings, GSI ``gsi1`` on gsi1pk/gsi1sk)."""

    def __init__(self, table_name: str, *, region_name: str | None = None, client: Any = None):
        import boto3
        from boto3.dynamodb.conditions import Key

        self._key = Key
        resource = boto3.resource("dynamodb", region_name=region_name) if client is None else client
        self.table = resource.Table(table_name)

    def put(self, item: dict[str, Any]) -> None:
        self.table.put_item(Item={k: v for k, v in item.items() if v is not None})

    def get(self, pk: str, sk: str) -> dict[str, Any] | None:
        return self.table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")

    def _pages(self, **kwargs: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            page = self.table.query(**kwargs)
            items += page.get("Items", [])
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def query(self, pk: str, sk_prefix: str = "") -> list[dict[str, Any]]:
        condition = self._key("pk").eq(pk)
        if sk_prefix:
            condition = condition & self._key("sk").begins_with(sk_prefix)
        return self._pages(KeyConditionExpression=condition, ConsistentRead=True)

    def query_index(self, gsi1pk: str) -> list[dict[str, Any]]:
        # GSIs are eventually consistent; used only for "latest task" and "proposals of a request".
        return self._pages(IndexName="gsi1", KeyConditionExpression=self._key("gsi1pk").eq(gsi1pk))

    def delete(self, pk: str, sk: str) -> None:
        self.table.delete_item(Key={"pk": pk, "sk": sk})


_counter = itertools.count()


def _seq() -> str:
    return f"{time.time_ns():020d}-{next(_counter) % 1_000_000:06d}"


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


class DynamoStore:
    """``Store`` on a ``KeyValue`` backend. Same method names, arguments and return shapes."""

    def __init__(self, kv: KeyValue) -> None:
        self.kv = kv

    @classmethod
    def from_table(cls, table_name: str, *, region_name: str | None = None) -> DynamoStore:
        return cls(DynamoKV(table_name, region_name=region_name))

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
        body = {
            "role": role,
            "all_data": bool(all_data),
            "department_codes": list(department_codes),
            "project_ids": list(project_ids),
        }
        self.kv.put(
            {
                "pk": f"GRANT#{subject_type}#{subject}",
                "sk": hashlib.sha256(_dumps(body).encode()).hexdigest()[:32],
                "subject_type": subject_type,
                "grant": _dumps(body),
            }
        )

    def grants_for(self, user_id: str, groups: tuple[str, ...]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for subject_type, subject in [("user", user_id), *(("group", g) for g in groups)]:
            for item in self.kv.query(f"GRANT#{subject_type}#{subject}"):
                body = json.loads(item["grant"])
                rows.append(
                    {
                        "subject_type": subject_type,
                        "role": body["role"],
                        "all_data": bool(body["all_data"]),
                        "department_codes": tuple(body["department_codes"]),
                        "project_ids": tuple(body["project_ids"]),
                    }
                )
        return rows

    def set_default_cost_basis(self, user_id: str, cost_basis: str | None) -> None:
        self.kv.put({"pk": f"USER#{user_id}", "sk": "SETTINGS", "default_cost_basis": cost_basis})

    def default_cost_basis(self, user_id: str) -> str | None:
        item = self.kv.get(f"USER#{user_id}", "SETTINGS")
        return item.get("default_cost_basis") if item else None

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
        existing = self.kv.get(f"TASK#{request_id}", "TASK")
        created_at = existing["created_at"] if existing else now
        self.kv.put(
            {
                "pk": f"TASK#{request_id}",
                "sk": "TASK",
                "gsi1pk": f"THREAD#{thread_id}",
                "gsi1sk": f"{created_at}#{request_id}",
                "request_id": request_id,
                "thread_id": thread_id,
                "user_id": user_id,
                "status": status,
                "intent": intent,
                "question": question,
                "answer": answer,
                "versions": _dumps(versions or {}),
                "created_at": created_at,
                "updated_at": now,
            }
        )

    @staticmethod
    def _task(item: dict[str, Any]) -> dict[str, Any]:
        keys = ("request_id", "thread_id", "user_id", "status", "intent", "question", "answer")
        task = {key: item.get(key) for key in keys}
        task.update(
            versions=json.loads(item["versions"]),
            created_at=item["created_at"],
            updated_at=item["updated_at"],
        )
        return task

    def get_task(self, request_id: str) -> dict[str, Any] | None:
        item = self.kv.get(f"TASK#{request_id}", "TASK")
        return self._task(item) if item else None

    def latest_task_for_thread(self, thread_id: str) -> dict[str, Any] | None:
        items = self.kv.query_index(f"THREAD#{thread_id}")
        if not items:
            return None
        latest = max(items, key=lambda item: item["gsi1sk"])
        return self.get_task(latest["request_id"])

    # ---------------------------------------------------------------- evidence

    def save_evidence(self, request_id: str, kind: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        for old in self.kv.query(f"REQ#{request_id}", "EVIDENCE#"):
            if old.get("kind") == kind:
                self.kv.delete(old["pk"], old["sk"])
        for item in items:
            self.kv.put(
                {
                    "pk": f"REQ#{request_id}",
                    "sk": f"EVIDENCE#{_seq()}",
                    "kind": kind,
                    "ref_id": str(item.get("fact_id") or item.get("ref_id") or ""),
                    "detail": _dumps(item),
                }
            )

    def evidence_for(self, request_id: str) -> list[dict[str, Any]]:
        return [
            {"kind": item["kind"], "ref_id": item["ref_id"], **json.loads(item["detail"])}
            for item in self.kv.query(f"REQ#{request_id}", "EVIDENCE#")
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
        self.kv.put(
            {
                "pk": f"REQ#{request_id}",
                "sk": f"AUDIT#{_seq()}",
                "occurred_at": _now(),
                "user_id": user_id,
                "actor": actor,
                "event_type": event_type,
                "detail": _dumps(redact(detail or {})),
            }
        )

    def audit_for(self, request_id: str) -> list[dict[str, Any]]:
        return [
            {
                "occurred_at": item["occurred_at"],
                "user_id": item["user_id"],
                "actor": item["actor"],
                "event_type": item["event_type"],
                "detail": json.loads(item["detail"]),
            }
            for item in self.kv.query(f"REQ#{request_id}", "AUDIT#")
        ]

    # ---------------------------------------------------------------- proposals

    def _put_proposal(self, row: dict[str, Any]) -> None:
        self.kv.put(
            {
                "pk": f"PROPOSAL#{row['proposal_id']}",
                "sk": "PROPOSAL",
                "gsi1pk": f"PROPREQ#{row['request_id']}",
                "gsi1sk": row["proposal_id"],
                **row,
            }
        )

    def save_proposal(
        self, draft: dict[str, Any], *, request_id: str, thread_id: str, user_id: str
    ) -> dict[str, Any]:
        """Store a new draft. A proposal already submitted keeps its status and ticket."""
        now = _now()
        existing = self.kv.get(f"PROPOSAL#{draft['proposal_id']}", "PROPOSAL")
        if existing is None:
            self._put_proposal(
                {
                    "proposal_id": draft["proposal_id"],
                    "request_id": request_id,
                    "thread_id": thread_id,
                    "user_id": user_id,
                    "recommendation_id": draft["recommendation_id"],
                    "status": "draft",
                    "draft": _dumps(draft),
                    "edits": "[]",
                    "ticket_key": None,
                    "created_at": now,
                    "updated_at": now,
                }
            )
        elif existing["status"] in ("draft", "discarded", "failed"):
            row = {k: v for k, v in existing.items() if k not in ("pk", "sk", "gsi1pk", "gsi1sk")}
            row.update(
                request_id=request_id,
                thread_id=thread_id,
                user_id=user_id,
                status="draft",
                draft=_dumps(draft),
                updated_at=now,
            )
            self._put_proposal(row)
        stored = self.get_proposal(draft["proposal_id"])
        assert stored is not None
        return stored

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        item = self.kv.get(f"PROPOSAL#{proposal_id}", "PROPOSAL")
        if item is None:
            return None
        keys = (
            "proposal_id", "request_id", "thread_id", "user_id", "recommendation_id",
            "status", "ticket_key", "created_at", "updated_at",
        )  # fmt: skip
        row = {key: item.get(key) for key in keys}
        row.update(draft=json.loads(item["draft"]), edits=json.loads(item["edits"]))
        return row

    def update_proposal(
        self,
        proposal_id: str,
        *,
        status: str | None = None,
        ticket_key: str | None = None,
        draft: dict[str, Any] | None = None,
        edit: dict[str, Any] | None = None,
    ) -> None:
        item = self.kv.get(f"PROPOSAL#{proposal_id}", "PROPOSAL")
        if item is None:
            raise KeyError(proposal_id)
        row = {k: v for k, v in item.items() if k not in ("pk", "sk", "gsi1pk", "gsi1sk")}
        row["updated_at"] = _now()
        if status:
            row["status"] = status
        if ticket_key:
            row["ticket_key"] = ticket_key
        if draft is not None:
            row["draft"] = _dumps(draft)
        if edit is not None:
            row["edits"] = json.dumps([*json.loads(row["edits"]), {"at": _now(), **redact(edit)}])
        self._put_proposal(row)

    def proposals_for(self, request_id: str) -> list[dict[str, Any]]:
        ids = sorted(item["proposal_id"] for item in self.kv.query_index(f"PROPREQ#{request_id}"))
        return [proposal for proposal in map(self.get_proposal, ids) if proposal]


def dynamo_store_from_env(env: Iterable[tuple[str, str]] | None = None) -> DynamoStore | None:
    """``DynamoStore`` on the table named by FINOPS_DYNAMODB_TABLE, or ``None`` if unset."""
    import os

    values = dict(env) if env is not None else os.environ
    table = (values.get(TABLE_ENV) or "").strip()
    if not table:
        return None
    region = values.get("AWS_REGION") or values.get("AWS_DEFAULT_REGION") or None
    return DynamoStore.from_table(table, region_name=region)
