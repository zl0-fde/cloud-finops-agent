"""Revoked documents: taken out of every search at once, without rebuilding the index.

A revocation says a document version must not be cited any more, for example
because it was published by mistake or contains an error. Expiry is different:
it is handled by ``effective_to``, and an expired version is still found by a
search for a date when it was in force.

How a revocation takes effect, in two layers:

1. At once: the search service drops revoked passages before ranking, so they
   reach no ranking, model or log. The list is kept apart from the indexes, so
   it applies to every index the alias may point at, including one rolled back
   to. Nothing has to be replayed after a rollback.
2. At the next rebuild: ``prebuilt.build`` reads the same list and creates no
   passages for revoked versions; the manifest records them as excluded.
   A live index that still holds a revoked version is reported at start-up.

The list is an append-only log of revoke and unrevoke entries. With a file path
(``FINOPS_REVOCATIONS``) every entry is appended to a JSON-lines file and the file
is replayed when the service starts. A file that cannot be read stops the start:
serving without a revocation that should apply is worse than not serving.

Modes:
- ``all`` (default): the version is excluded for every search date, including
  searches for dates before the revocation.
- ``from_revoked_at``: excluded only for searches on or after the revocation date.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

RevocationMode = Literal["all", "from_revoked_at"]
REVOCATIONS_ENV = "FINOPS_REVOCATIONS"
ALL_VERSIONS = "*"


class RevocationError(ValueError):
    pass


@dataclass(frozen=True)
class Revocation:
    sequence: int
    action: Literal["revoke", "unrevoke"]
    document_id: str
    version: str  # "*" means every version of the document
    at: str  # ISO timestamp of the revocation (or of its withdrawal)
    reason: str
    mode: RevocationMode = "all"
    by: str = ""

    @property
    def label(self) -> str:
        version = "all versions" if self.version == ALL_VERSIONS else f"v{self.version}"
        return f"{self.document_id} {version}"

    def excludes(self, document_id: str, version: str, day: date) -> bool:
        if document_id != self.document_id or self.version not in (ALL_VERSIONS, version):
            return False
        if self.mode == "from_revoked_at":
            return day >= datetime.fromisoformat(self.at).date()
        return True


def _parse_time(value: datetime | str | None) -> str:
    if value is None:
        moment = datetime.now(UTC)
    elif isinstance(value, str):
        moment = datetime.fromisoformat(value)
    else:
        moment = value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.isoformat()


class RevocationList:
    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path else None
        self._entries: list[Revocation] = []
        self._lock = threading.Lock()
        if self._path and self._path.exists():
            self._load(self._path)

    @classmethod
    def from_environment(cls) -> RevocationList:
        return cls(os.environ.get(REVOCATIONS_ENV) or None)

    # ------------------------------------------------------------- changes

    def revoke(
        self,
        document_id: str,
        version: str | None,
        *,
        reason: str,
        revoked_at: datetime | str | None = None,
        mode: RevocationMode = "all",
        by: str = "",
    ) -> Revocation:
        if not document_id.strip() or not reason.strip():
            raise RevocationError("A revocation needs a document id and a reason")
        if mode not in ("all", "from_revoked_at"):
            raise RevocationError(f"Unknown revocation mode {mode!r}")
        return self._append("revoke", document_id, version, reason, revoked_at, mode, by)

    def unrevoke(
        self,
        document_id: str,
        version: str | None,
        *,
        reason: str,
        at: datetime | str | None = None,
        by: str = "",
    ) -> Revocation:
        """Withdraw a revocation. The original entry stays in the log."""
        key = (document_id.strip(), (version or ALL_VERSIONS).strip())
        if key not in {(item.document_id, item.version) for item in self.active()}:
            raise RevocationError(f"{document_id} {version or 'all versions'} is not revoked")
        return self._append("unrevoke", document_id, version, reason, at, "all", by)

    def _append(
        self,
        action: Literal["revoke", "unrevoke"],
        document_id: str,
        version: str | None,
        reason: str,
        at: datetime | str | None,
        mode: RevocationMode,
        by: str,
    ) -> Revocation:
        with self._lock:
            entry = Revocation(
                sequence=len(self._entries) + 1,
                action=action,
                document_id=document_id.strip(),
                version=(version or ALL_VERSIONS).strip(),
                at=_parse_time(at),
                reason=reason.strip(),
                mode=mode,
                by=by,
            )
            if self._path:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
            self._entries.append(entry)
            return entry

    def _load(self, path: Path) -> None:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                entry = Revocation(**json.loads(line))
            except (ValueError, TypeError) as exc:
                raise RevocationError(f"{path.name} line {number} cannot be read") from exc
            if entry.sequence != len(self._entries) + 1:
                raise RevocationError(f"{path.name} line {number}: sequence out of order")
            self._entries.append(entry)

    # ------------------------------------------------------------- queries

    @property
    def entries(self) -> tuple[Revocation, ...]:
        return tuple(self._entries)

    def active(self) -> list[Revocation]:
        """Revocations in force after replaying the log in order."""
        current: dict[tuple[str, str], Revocation] = {}
        for entry in self._entries:
            key = (entry.document_id, entry.version)
            if entry.action == "revoke":
                current[key] = entry
            else:
                current.pop(key, None)
        return list(current.values())

    def excluding(self, document_id: str, version: str, day: date) -> Revocation | None:
        """The revocation that removes this version from a search for ``day``, if any."""
        return next(
            (item for item in self.active() if item.excludes(document_id, version, day)), None
        )

    @property
    def version(self) -> str:
        """Changes with every entry; empty while nothing was ever revoked."""
        if not self._entries:
            return ""
        digest = hashlib.sha256(
            json.dumps([asdict(entry) for entry in self._entries], sort_keys=True).encode()
        ).hexdigest()
        return f"rev-{len(self._entries)}-{digest[:8]}"
