"""The Jira adapter against an in-memory Jira: one ticket per proposal, resolutions, failures."""

import json
import re

import httpx
import pytest

from finops_agent.identity.seed import CLOUD_ENGINEER
from finops_agent.runtime.local import build_local_runtime
from finops_agent.synthetic.scenarios import ENDING_PROJECT
from finops_agent.ticketing.factory import tickets_from_env
from finops_agent.ticketing.jira import JiraSettings, JiraTickets, TicketingUnavailable

SETTINGS = JiraSettings(url="https://jira.example", project="OPS", user="bot@x", token="t0k3n")


class FakeJira:
    """Enough of the Jira REST API v3: create an issue, search by labels."""

    def __init__(self) -> None:
        self.issues: list[dict] = []
        self.fail_next: list[int] = []
        self.requests: list[httpx.Request] = []
        self.searchable = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0), json={"errorMessages": ["no"]})
        if request.method == "POST" and request.url.path == "/rest/api/3/issue":
            fields = json.loads(request.content)["fields"]
            key = f"OPS-{len(self.issues) + 1}"
            state = {"status": {"name": "To Do"}, "resolution": None, "resolutiondate": None}
            self.issues.append({"key": key, "fields": {**fields, **state}})
            return httpx.Response(201, json={"key": key})
        if request.method == "GET" and request.url.path == "/rest/api/3/search/jql":
            jql = request.url.params["jql"]
            labels = re.findall(r'labels = "([^"]+)"', jql)
            found = [
                i for i in self.issues if all(label in i["fields"]["labels"] for label in labels)
            ]
            return httpx.Response(200, json={"issues": found if self.searchable else []})
        return httpx.Response(404, json={})

    def resolve(self, key: str, name: str, on: str) -> None:
        issue = next(i for i in self.issues if i["key"] == key)
        issue["fields"].update(status={"name": "Done"}, resolution={"name": name},
                               resolutiondate=f"{on}T10:00:00.000+0000")  # fmt: skip


@pytest.fixture
def jira():
    fake = FakeJira()
    return fake, JiraTickets(SETTINGS, transport=httpx.MockTransport(fake.handler))


def create(tickets, proposal="PRO-1"):
    return tickets.create_or_get(proposal_id=proposal, project_id="PRJ-0103",
                                 summary="Delete the idle volume", description={"saving": "606.60"},
                                 assignee="project owner", reporter="ravi.kumar")  # fmt: skip


def test_one_issue_per_proposal_and_who_asked_is_kept(jira):
    fake, tickets = jira
    first, created = create(tickets)
    again, created_again = create(tickets)  # a retry after a timeout
    assert (created, created_again) == (True, False)
    assert first.key == again.key == "OPS-1" and len(fake.issues) == 1
    assert (first.proposal_id, first.project_id, first.reporter, first.assignee) == (
        "PRO-1",
        "PRJ-0103",
        "ravi.kumar",
        "project owner",
    )
    body = json.loads(next(r for r in fake.requests if r.method == "POST").content)["fields"]
    assert body["project"] == {"key": "OPS"} and body["description"]["type"] == "doc"
    assert "finops-proposal-PRO-1" in body["labels"]
    auth = fake.requests[0].headers["authorization"]
    assert auth.startswith("Basic ") and "t0k3n" not in auth  # encoded, never in clear text


def test_a_race_that_made_two_issues_always_answers_the_lowest(jira):
    fake, tickets = jira
    create(tickets)
    fake.issues.append({**fake.issues[0], "key": "OPS-2"})
    fake.issues.reverse()
    assert tickets.by_proposal("PRO-1").key == "OPS-1"


def test_resolutions_for_savings_realisation(jira):
    fake, tickets = jira
    assert tickets.resolution("PRO-9") is None
    create(tickets)
    assert tickets.resolution("PRO-1") == ("Open", None)
    fake.resolve("OPS-1", "Done", "2026-03-10")
    assert tickets.resolution("PRO-1") == ("Done", "2026-03-10")
    fake.resolve("OPS-1", "Won't Do", "2026-03-11")
    assert tickets.resolution("PRO-1") == ("Won't Do", "2026-03-11")


@pytest.mark.parametrize(("status", "code"), [(429, "throttled"), (503, "unavailable"),
                                              (400, "rejected")])  # fmt: skip
def test_failures_are_reported_not_raised_as_crashes(jira, status, code):
    fake, tickets = jira
    fake.fail_next = [status]
    with pytest.raises(TicketingUnavailable) as failure:
        create(tickets)
    assert failure.value.code == code and "t0k3n" not in str(failure.value)


def test_settings_require_https_and_a_token():
    with pytest.raises(ValueError):
        JiraSettings.from_env({"FINOPS_JIRA_URL": "http://jira", "FINOPS_JIRA_TOKEN": "x",
                               "FINOPS_JIRA_PROJECT": "OPS"})  # fmt: skip
    with pytest.raises(ValueError):
        JiraSettings.from_env({"FINOPS_JIRA_URL": "https://jira"})
    empty = httpx.MockTransport(lambda request: httpx.Response(200, json={"issues": []}))
    pat = JiraTickets(
        JiraSettings(url="https://j", project="OPS", user=None, token="pat"), transport=empty
    )
    assert pat._client.headers["authorization"] == "Bearer pat"
    stand_in = tickets_from_env({"FINOPS_STORE_URL": "sqlite://"})
    assert type(stand_in).__name__ == "TicketTracker"


def test_a_reviewed_proposal_raises_one_jira_issue_through_the_agent(gold_path, jira):
    fake, tickets = jira
    question = f"How can we save money on {ENDING_PROJECT.project_id}?"
    with build_local_runtime(gold_path, as_of="2026-06-22", tickets=tickets) as runtime:
        token = runtime.token_for(CLOUD_ENGINEER)
        # Jira is down for longer than the gateway's bounded retries: nothing is raised,
        # the proposal is marked failed and can be submitted again later.
        waiting = runtime.service.ask(token, question)
        fake.fail_next = [503] * 20
        failed = runtime.service.review(token, waiting.thread_id, {"action": "submit"})
        (result,) = failed.review["results"]
        assert result["status"] == "failed" and not result.get("ticket_key")
        assert fake.issues == []

        # One throttled call is recovered: the gateway checks whether the ticket
        # exists before trying again, so exactly one issue is made.
        fake.fail_next = []
        again = runtime.service.ask(token, question)
        fake.fail_next = [429]
        done = runtime.service.review(token, again.thread_id, {"action": "submit"})
        (result,) = done.review["results"]
        assert result["ticket_key"] == "OPS-1" and len(fake.issues) == 1
        assert runtime.store.get_proposal(result["proposal_id"])["ticket_key"] == "OPS-1"
