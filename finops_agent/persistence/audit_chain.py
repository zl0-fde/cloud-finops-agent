"""Tamper evidence for the audit trail.

Every audit event stores ``hash = sha256(prev_hash | canonical content)``, where
``prev_hash`` is the hash of the event before it. Changing, deleting or inserting
an event breaks the chain from that point on, and ``verify`` names the first event
that does not fit.

    python -m finops_agent.persistence.audit_chain     # exit 1 if the chain is broken

This shows tampering; it does not prevent it. Someone with write access to the
database could rewrite the whole chain, so for stronger guarantees publish the
latest hash elsewhere (``--anchor`` prints it, for example into a ticket or a log
store) and check later that it is still part of the chain. Retention may delete
the oldest events: the chain is then checked from the first event that is left.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from typing import Any

from sqlalchemy import select

FIELDS = ("request_id", "occurred_at", "user_id", "actor", "event_type", "detail")


def event_hash(prev_hash: str | None, event: dict[str, Any]) -> str:
    canonical = json.dumps({field: event[field] for field in FIELDS}, sort_keys=True,
                           ensure_ascii=False)  # fmt: skip
    return hashlib.sha256(f"{prev_hash or ''}|{canonical}".encode()).hexdigest()


def verify(engine: Any) -> dict[str, Any]:
    """Walk the chain in insertion order. Returns ok, events checked and the first break."""
    from finops_agent.persistence.store import audit_events

    checked = 0
    previous: str | None = None
    started = False
    with engine.connect() as connection:
        rows = connection.execute(select(audit_events).order_by(audit_events.c.id)).mappings()
        for row in rows:
            if row["hash"] is None:
                if started:
                    return {"ok": False, "checked": checked, "broken_at": row["id"],
                            "reason": "an event without a hash inside the chain"}  # fmt: skip
                continue  # written before the chain existed
            if started and row["prev_hash"] != previous:
                return {"ok": False, "checked": checked, "broken_at": row["id"],
                        "reason": "the link to the previous event does not match"}  # fmt: skip
            if event_hash(row["prev_hash"], dict(row)) != row["hash"]:
                return {"ok": False, "checked": checked, "broken_at": row["id"],
                        "reason": "the event's content does not match its hash"}  # fmt: skip
            started = True
            previous = row["hash"]
            checked += 1
    return {"ok": True, "checked": checked, "broken_at": None, "latest_hash": previous}


def main(argv: list[str] | None = None) -> int:
    from finops_agent.persistence.store import create_store_engine

    parser = argparse.ArgumentParser(description="Check the audit trail's hash chain")
    parser.add_argument("--anchor", action="store_true", help="print only the latest hash")
    options = parser.parse_args(argv)
    engine = create_store_engine(os.environ.get("FINOPS_STORE_URL") or "build/finops.db")
    result = verify(engine)
    if options.anchor:
        print(result.get("latest_hash") or "")
    else:
        print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
