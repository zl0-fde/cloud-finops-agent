"""What the agent remembers about a user across sessions.

Two records per user, in a LangGraph Store under the namespace
``("user_memory", user_id)``:

- ``preferences``: the user's usual project and default cost basis. Set by the
  user, never inferred.
- ``frequent_topics``: what the user keeps asking about, written once a day by
  ``finops_agent.memory.summarise`` from their past questions.

Rules this module enforces, whatever the caller does:

- Memory is read by user id only. There is no search and no embedding index: a
  user has two small records, so all of it is read every time and nothing can
  be missed or leak in from a similar-looking neighbour.
- No amounts. A cost figure is only ever true for one query on one day, so it
  is fetched again each time; a record that contains one is refused.
- Memory only suggests. A remembered project is offered to the user and used
  after they confirm it, and only while they may still see it (the workflow
  checks that through the query service, not here).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Protocol
from urllib.parse import quote, unquote

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from finops_agent.contracts.query import CostBasis

NAMESPACE = "user_memory"
PREFERENCES = "preferences"
FREQUENT_TOPICS = "frequent_topics"
MAX_TOPICS = 5

_PROJECT_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
# A currency code or symbol next to a number, a number with thousands separators
# or cents, or a number with a magnitude word: all read as an amount. Plain small
# integers ("top 5 services", "last 3 months") and months ("2026-05") are not.
_AMOUNT = re.compile(
    r"(?:[$€£¥]|\b(?:SGD|USD|EUR|GBP|AUD|MYR|JPY|CNY|RMB|HKD)\b)\s*-?\d"
    r"|\b\d[\d,.]*\s*(?:SGD|USD|EUR|GBP|AUD|MYR|JPY|CNY|RMB|HKD|dollars?|bucks)\b"
    r"|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b"
    r"|\b\d+\.\d{2}\b"
    r"|\b\d+(?:\.\d+)?\s?(?:k|m|mn|bn|thousand|million|billion)\b",
    re.IGNORECASE,
)


def contains_amount(text: str) -> bool:
    """Whether the text states something that reads as a cost figure."""
    return bool(_AMOUNT.search(text))


class MemoryRejected(ValueError):
    """The record breaks a memory rule (for example, it contains an amount)."""


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_project_id: str | None = Field(default=None, pattern=_PROJECT_ID)
    default_cost_basis: CostBasis | None = None

    @property
    def is_empty(self) -> bool:
        return self.default_project_id is None and self.default_cost_basis is None


class Topic(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=3, max_length=80)
    project_id: str | None = Field(default=None, pattern=_PROJECT_ID)
    last_asked_at: date

    @field_validator("topic")
    @classmethod
    def _no_amount(cls, value: str) -> str:
        if contains_amount(value):
            raise ValueError("a topic must not contain an amount")
        return " ".join(value.split())


class FrequentTopics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topics: list[Topic] = Field(default_factory=list, max_length=MAX_TOPICS)
    # Questions asked before this moment are already reflected in ``topics``.
    summarised_until: datetime
    model_id: str = Field(max_length=120)
    prompt_version: str = Field(max_length=40)


class KeyValueStore(Protocol):
    """The part of ``langgraph.store.base.BaseStore`` that memory uses."""

    def get(self, namespace: tuple[str, ...], key: str) -> Any: ...

    def put(self, namespace: tuple[str, ...], key: str, value: dict[str, Any]) -> None: ...

    def delete(self, namespace: tuple[str, ...], key: str) -> None: ...

    def list_namespaces(self, *, prefix: tuple[str, ...], limit: int, offset: int) -> Any: ...


def _namespace(user_id: str) -> tuple[str, str]:
    """``("user_memory", <user id>)``.

    The Store does not allow a period in a namespace label, and user ids have them
    ("fiona.tan", an e-mail address), so the id is percent-encoded. The encoding is
    one-to-one: two different users can never share a namespace.
    """
    if not user_id or not user_id.strip():
        raise ValueError("A user id is required to read or write memory")
    return (NAMESPACE, quote(user_id, safe="").replace(".", "%2E"))


class UserMemory:
    """Typed access to one user's records. Every method takes the user id."""

    def __init__(self, store: KeyValueStore) -> None:
        self._store = store

    def _read(self, user_id: str, key: str) -> dict[str, Any] | None:
        item = self._store.get(_namespace(user_id), key)
        return dict(item.value) if item is not None else None

    # ------------------------------------------------------------- preferences

    def preferences(self, user_id: str) -> Preferences:
        value = self._read(user_id, PREFERENCES)
        if value is None:
            return Preferences()
        try:
            return Preferences.model_validate(value)
        except ValidationError:
            # A record this version cannot read is treated as absent, not trusted.
            return Preferences()

    def set_preferences(self, user_id: str, preferences: Preferences) -> Preferences:
        checked = Preferences.model_validate(preferences.model_dump())
        if checked.is_empty:
            self._store.delete(_namespace(user_id), PREFERENCES)
        else:
            self._store.put(_namespace(user_id), PREFERENCES, checked.model_dump(mode="json"))
        return checked

    # --------------------------------------------------------- frequent topics

    def frequent_topics(self, user_id: str) -> FrequentTopics | None:
        value = self._read(user_id, FREQUENT_TOPICS)
        if value is None:
            return None
        try:
            return FrequentTopics.model_validate(value)
        except ValidationError:
            return None

    def set_frequent_topics(self, user_id: str, topics: FrequentTopics) -> None:
        try:
            checked = FrequentTopics.model_validate(topics.model_dump())
        except ValidationError as exc:
            raise MemoryRejected(str(exc)) from None
        self._store.put(_namespace(user_id), FREQUENT_TOPICS, checked.model_dump(mode="json"))

    # ------------------------------------------------------------ view, forget

    def view(self, user_id: str) -> dict[str, Any]:
        """Everything remembered about the user, as they are shown it."""
        topics = self.frequent_topics(user_id)
        return {
            "preferences": self.preferences(user_id).model_dump(mode="json"),
            "frequent_topics": topics.model_dump(mode="json") if topics else None,
        }

    def forget(self, user_id: str) -> None:
        """Delete everything remembered about the user."""
        for key in (PREFERENCES, FREQUENT_TOPICS):
            self._store.delete(_namespace(user_id), key)

    def users(self) -> list[str]:
        """The ids of every user with a memory record (for the daily job only)."""
        found: list[str] = []
        offset = 0
        while True:
            page = self._store.list_namespaces(prefix=(NAMESPACE,), limit=500, offset=offset)
            found += [unquote(namespace[1]) for namespace in page if len(namespace) == 2]
            if len(page) < 500:
                return sorted(set(found))
            offset += len(page)

    def suggested_projects(self, user_id: str) -> list[dict[str, Any]]:
        """Projects worth offering when a question does not say which one.

        The user's own default first, then the projects of their frequent topics,
        most recently asked first. Ids only: names, and whether the user may still
        see the project, are looked up again by the caller.
        """
        suggestions: list[dict[str, Any]] = []
        default = self.preferences(user_id).default_project_id
        if default:
            suggestions.append({"project_id": default, "reason": "default_project"})
        topics = self.frequent_topics(user_id)
        ranked = (
            sorted(topics.topics, key=lambda t: t.last_asked_at, reverse=True) if topics else []
        )
        for topic in ranked:
            known = {item["project_id"] for item in suggestions}
            if topic.project_id and topic.project_id not in known:
                suggestions.append(
                    {
                        "project_id": topic.project_id,
                        "reason": "frequent_topic",
                        "topic": topic.topic,
                    }
                )
        return suggestions
