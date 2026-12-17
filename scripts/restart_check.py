"""Checks that a draft waiting for review survives a restart of the API container.

    python scripts/restart_check.py ask       # before: ask, a draft waits for review
    docker compose restart api
    python scripts/restart_check.py submit    # after: sign in again, submit, see the ticket

Only the standard library is used, so it runs on the CI host without installing
anything. The thread id is kept in a temporary file between the two steps.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

API = "http://127.0.0.1:8000"
# Outside the checkout: it holds a (short-lived, demo) token between the two steps.
STATE = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / "finops-restart-check.json"
USER = "ravi.kumar"
QUESTION = "How can we save money on PRJ-0103?"


def call(method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
    request = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"content-type": "application/json"}
        | ({"authorization": f"Bearer {token}"} if token else {}),
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def token() -> str:
    return call("POST", "/demo/login", {"user_id": USER})["access_token"]


def main(step: str) -> int:
    if step == "ask":
        first = token()
        answer = call("POST", "/v1/questions", {"question": QUESTION}, first)
        drafts = [p["proposal_id"] for p in answer["proposals"] if p["status"] == "draft"]
        assert answer["status"] == "waiting_for_review" and drafts, answer["status"]
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(
            json.dumps({"thread_id": answer["thread_id"], "drafts": drafts, "token": first})
        )
        print(f"Waiting for review: {drafts} in thread {answer['thread_id']}")
        return 0
    saved = json.loads(STATE.read_text())
    # The token from before the restart still works: the signing key is on a volume.
    call("GET", "/v1/memory", None, saved["token"])
    done = call(
        "POST",
        f"/v1/threads/{saved['thread_id']}/review",
        {"action": "submit", "proposal_ids": saved["drafts"]},
        token(),
    )
    tickets = [r["ticket_key"] for r in (done.get("review") or {}).get("results", [])]
    assert done["status"] == "completed" and all(tickets), done
    print(f"Submitted after the restart: tickets {tickets}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
