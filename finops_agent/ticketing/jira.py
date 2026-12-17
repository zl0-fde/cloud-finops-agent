"""Jira (Cloud or Data Center) behind the same interface as the stand-in tracker.

    FINOPS_JIRA_URL=https://yourcompany.atlassian.net
    FINOPS_JIRA_PROJECT=OPS
    FINOPS_JIRA_USER=finops-bot@yourcompany.com   # Jira Cloud: with an API token
    FINOPS_JIRA_TOKEN=...                         # Cloud API token, or a Data Center PAT

- **One ticket per proposal.** Each issue carries the label
  ``finops-proposal-<proposal_id>``. ``create_or_get`` looks for it first, so a
  retry after a timeout never makes a second ticket. If two calls race and both
  create one, the lowest key is returned by every later lookup.
- **Who asked.** The verified user and the role who must approve are written into
  the description and labels; Jira's own reporter is the integration account and
  no Jira account is assigned (the agent knows roles, not Jira accounts).
- **Realisation.** ``resolution`` reads whether the issue was resolved, as done or
  as "Won't Do", and on which day (``finops_agent/savings``).
- **Failures.** Throttling (429) and Jira errors (5xx, timeouts) raise
  ``TicketingUnavailable``; the ticket tool turns that into a clear error, and the
  proposal stays submittable. The token is never logged or returned.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from finops_agent.ticketing.tracker import Ticket

LABEL_PREFIX = "finops-proposal-"
AGENT_LABEL = "finops-agent"


class TicketingUnavailable(RuntimeError):
    """The ticketing system did not answer usefully. ``code`` is throttled or unavailable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class JiraSettings:
    url: str
    project: str
    user: str | None
    token: str
    issue_type: str = "Task"
    won_t_do: tuple[str, ...] = ("Won't Do", "Won't Fix", "Declined", "Cancelled", "Duplicate")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> JiraSettings:
        url = (env.get("FINOPS_JIRA_URL") or "").strip().rstrip("/")
        token = (env.get("FINOPS_JIRA_TOKEN") or "").strip()
        project = (env.get("FINOPS_JIRA_PROJECT") or "").strip()
        if not (url and token and project):
            raise ValueError(
                "FINOPS_JIRA_URL, FINOPS_JIRA_PROJECT and FINOPS_JIRA_TOKEN are required"
            )
        if not url.startswith("https://"):
            raise ValueError("FINOPS_JIRA_URL must use https")
        return cls(
            url=url,
            project=project,
            user=(env.get("FINOPS_JIRA_USER") or "").strip() or None,
            token=token,
            issue_type=(env.get("FINOPS_JIRA_ISSUE_TYPE") or "Task").strip(),
        )


def _paragraphs(lines: list[str]) -> dict[str, Any]:
    """A plain Atlassian Document Format body: one paragraph per line."""
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": line}]}
            for line in lines
            if line
        ],
    }


class JiraTickets:
    def __init__(self, settings: JiraSettings, *, transport: Any = None) -> None:
        self.settings = settings
        auth = (settings.user, settings.token) if settings.user else None
        headers = {"Accept": "application/json"}
        if not settings.user:
            headers["Authorization"] = f"Bearer {settings.token}"  # Data Center PAT
        self._client = httpx.Client(
            base_url=settings.url, auth=auth, headers=headers, timeout=15.0, transport=transport
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> JiraTickets:
        return cls(JiraSettings.from_env(env))

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------- HTTP

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise TicketingUnavailable("unavailable", f"Jira: {type(exc).__name__}") from None
        if response.status_code == 429:
            raise TicketingUnavailable("throttled", "Jira: rate limited")
        if response.status_code >= 500:
            raise TicketingUnavailable("unavailable", f"Jira: HTTP {response.status_code}")
        if response.status_code >= 400:
            # A request Jira refuses (bad field, no permission) is not retryable.
            raise TicketingUnavailable(
                "rejected", f"Jira refused the request: HTTP {response.status_code}"
            )
        return response.json() if response.content else None

    def _search(self, jql: str, limit: int = 50) -> list[dict[str, Any]]:
        fields = "summary,status,labels,resolution,resolutiondate,description"
        found = self._call(
            "GET",
            "/rest/api/3/search/jql",
            params={"jql": jql, "fields": fields, "maxResults": limit},
        )
        return list(found.get("issues", []))

    # ---------------------------------------------------------------- tickets

    def _ticket(self, issue: dict[str, Any]) -> Ticket:
        fields = issue.get("fields", {})
        labels = fields.get("labels", [])
        proposal = next((label[len(LABEL_PREFIX):] for label in labels
                         if label.startswith(LABEL_PREFIX)), "")  # fmt: skip
        meta = {label.split(":", 1)[0]: label.split(":", 1)[1] for label in labels if ":" in label}
        return Ticket(
            key=issue["key"],
            proposal_id=proposal,
            project_id=meta.get("finops-project", ""),
            summary=fields.get("summary", ""),
            description="",
            assignee=meta.get("finops-approver", "").replace("_", " "),
            reporter=meta.get("finops-requested-by", ""),
            status=(fields.get("status") or {}).get("name", ""),
            resolved_on=(fields.get("resolutiondate") or "")[:10] or None,
        )

    def by_proposal(self, proposal_id: str) -> Ticket | None:
        issues = self._search(
            f'project = "{self.settings.project}" AND labels = "{LABEL_PREFIX}{proposal_id}" '
            "ORDER BY key ASC",
            limit=5,
        )
        if not issues:
            return None
        # A race can create two; every lookup returns the same (lowest-numbered) one.
        issues.sort(key=lambda issue: int(issue["key"].rsplit("-", 1)[1]))
        return self._ticket(issues[0])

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
        existing = self.by_proposal(proposal_id)
        if existing:
            return existing, False
        lines = [
            f"Proposal {proposal_id} for project {project_id}, submitted by {reporter} "
            f"after review in the FinOps Agent.",
            f"Approval required from: {assignee}.",
            "Details (from checked evidence; amounts are on the amortized basis):",
            *[
                f"{key}: {json.dumps(value, ensure_ascii=False)}"
                for key, value in sorted(description.items())
            ],
        ]
        self._call(
            "POST",
            "/rest/api/3/issue",
            json={
                "fields": {
                    "project": {"key": self.settings.project},
                    "issuetype": {"name": self.settings.issue_type},
                    "summary": summary[:255],
                    "description": _paragraphs(lines),
                    "labels": [
                        AGENT_LABEL,
                        f"{LABEL_PREFIX}{proposal_id}",
                        f"finops-project:{project_id}",
                        f"finops-requested-by:{reporter}",
                        f"finops-approver:{assignee.replace(' ', '_')}",
                    ],
                }
            },
        )
        # Read it back the way every later call will, so a race resolves to one ticket.
        created = self.by_proposal(proposal_id)
        if created is None:
            raise TicketingUnavailable("unavailable", "Jira: the new issue is not searchable yet")
        return created, True

    def all(self) -> list[Ticket]:
        return [self._ticket(issue) for issue in self._search(
            f'project = "{self.settings.project}" AND labels = "{AGENT_LABEL}" ORDER BY key ASC',
            limit=100,
        )]  # fmt: skip

    def resolution(self, proposal_id: str) -> tuple[str, str | None] | None:
        """("Done" | "Won't Do" | "Open", resolved_on) for the proposal's issue."""
        issues = self._search(
            f'project = "{self.settings.project}" AND labels = "{LABEL_PREFIX}{proposal_id}" '
            "ORDER BY key ASC",
            limit=5,
        )
        if not issues:
            return None
        issues.sort(key=lambda issue: int(issue["key"].rsplit("-", 1)[1]))
        fields = issues[0].get("fields", {})
        resolution = (fields.get("resolution") or {}).get("name")
        resolved_on = (fields.get("resolutiondate") or "")[:10] or None
        if not resolution:
            return ("Open", None)
        if resolution in self.settings.won_t_do:
            return ("Won't Do", resolved_on)
        return ("Done", resolved_on)
