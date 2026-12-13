"""The version bundle: which prompts, models, catalog, index and rules answered.

Every request records the bundle, so an answer can be traced to the exact
combination that produced it, and an evaluation run can be compared with
another one component at a time.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def version_bundle(components: dict[str, Any]) -> dict[str, Any]:
    """The components plus a short id that changes when any of them changes."""
    digest = hashlib.sha256(
        json.dumps(components, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return {**components, "bundle_id": f"vb-{digest[:12]}"}
