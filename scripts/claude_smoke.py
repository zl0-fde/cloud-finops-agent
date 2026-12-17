"""One cheap call per model role, to check the key and the model ids before a real run.

    FINOPS_MODEL_PROVIDER=anthropic ANTHROPIC_API_KEY=... python scripts/claude_smoke.py

Two short triage calls (a fraction of a cent). It prints the model that answered
and whether its reply passed the schema; it never prints the key.
"""

from __future__ import annotations

import os
import sys

from finops_agent.agents.factory import build_models
from finops_agent.agents.reasoner import ModelRouter, Triage, structured_call


def main() -> int:
    if (os.environ.get("FINOPS_MODEL_PROVIDER") or "scripted") == "scripted":
        print("Set FINOPS_MODEL_PROVIDER=anthropic first.")
        return 2
    models = build_models()
    router = ModelRouter(models, assignment={"haiku": "haiku", "sonnet": "sonnet"})
    payload = {
        "question": "How much did PRJ-0102 spend in July 2025?",
        "today": "2026-06-22",
        "known_parameters": {},
    }
    ok = True
    for role in ("haiku", "sonnet"):
        try:
            parsed, records = structured_call(router, role, "triage", payload, Triage)
        except Exception as exc:  # the adapter's errors carry the type only
            print(f"{role}: FAILED ({exc})")
            ok = False
            continue
        record = records[-1]
        good = parsed is not None and parsed.intent == "simple_lookup"
        ok &= good
        print(
            f"{role}: {record['model_id']} {'ok' if good else 'unexpected reply'} "
            f"({record.get('input_tokens', 0)} in, {record.get('output_tokens', 0)} out, "
            f"{record['elapsed_ms']} ms)"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
