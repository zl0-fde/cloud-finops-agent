"""Measured savings of carried-out proposals: months, every outcome, and the end-to-end run."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from finops_agent.api.serve import create_served_app
from finops_agent.persistence.store import Store
from finops_agent.savings import realisation
from finops_agent.savings.realisation import measure, months_for, run
from finops_agent.ticketing.tracker import TicketTracker

TODAY = date(2026, 6, 22)


@pytest.mark.parametrize(
    ("changed_on", "baseline", "measured"),
    [
        (date(2026, 3, 10), "2026-02", "2026-04"),
        (date(2026, 3, 1), "2026-02", "2026-04"),
        (date(2026, 3, 31), "2026-02", "2026-04"),  # April ends 30 days after
        (date(2026, 1, 31), "2025-12", "2026-03"),  # February would end after 28 days only
        (date(2025, 12, 15), "2025-11", "2026-01"),
    ],
)
def test_baseline_and_measured_months(changed_on, baseline, measured):
    assert months_for(changed_on) == (baseline, measured)


@dataclass
class Fact:
    fact_id: str
    value: Decimal
    unit: str


@dataclass
class Provenance:
    query_ids: tuple[str, ...]


@dataclass
class Result:
    status: str
    facts: list[Fact] = field(default_factory=list)
    provenance: Provenance = field(default_factory=lambda: Provenance(("q-1",)))


class Costs:
    """A stand-in query service: month -> (amount, currency) or a status."""

    def __init__(self, months: dict[str, object]) -> None:
        self.months = months
        self.specs = []

    def query_cost(self, principal, spec, as_of):
        self.specs.append((principal, spec))
        value = self.months.get(spec.period_start, "no_data")
        if isinstance(value, str):
            return Result(value)
        amount, currency = value
        return Result("ok", [Fact(f"fact-{spec.period_start}", Decimal(amount), currency)])


class Tickets:
    def __init__(self, status="Done", on="2026-03-10"):
        self.value = (status, on)

    def resolution(self, proposal_id):
        return self.value


PROPOSAL = {
    "proposal_id": "PRO-1",
    "ticket_key": "OPS-1",
    "draft": {
        "project_id": "PRJ-0103",
        "resource_id": "vol-gen-scratch",
        "currency": "SGD",
        "estimated_net_monthly_saving": "600.00",
    },
}


def test_a_carried_out_change_is_measured_per_day_and_compared_with_the_estimate():
    costs = Costs({"2026-02": ("560.00", "SGD"), "2026-04": ("150.00", "SGD")})
    record = measure(PROPOSAL, Tickets(), costs, TODAY)
    assert record["status"] == "measured"
    assert (record["baseline_period"], record["measured_period"]) == ("2026-02", "2026-04")
    # 560/28 = 20.00 a day before, 150/30 = 5.00 after: 15.00 * 30.4375 = 456.5625
    assert record["actual_monthly"] == "456.56"
    assert record["realisation_pct"] == "76.1"
    assert record["fact_ids"] == ["fact-2026-02", "fact-2026-04"]
    # The cost data is read with the job's own whole-scope principal, for one resource.
    principal, spec = costs.specs[0]
    assert principal.user_id == "savings-realisation-job" and spec.metric == "effective_cost"
    assert spec.filters == {"project_id": ("PRJ-0103",), "resource_id": ("vol-gen-scratch",)}


def test_a_deleted_resource_costs_nothing_in_the_measured_month():
    record = measure(PROPOSAL, Tickets(), Costs({"2026-02": ("560.00", "SGD")}), TODAY)
    assert record["status"] == "measured" and record["measured_cost"] == "0.00"
    assert record["actual_monthly"] == "608.75" and "counted as zero" in record["note"]


@pytest.mark.parametrize(
    ("tickets", "months", "status"),
    [
        (Tickets("Open", None), {}, "waiting_for_change"),
        (Tickets("Won't Do", "2026-03-10"), {}, "dropped"),
        (Tickets("Done", "2026-05-20"), {"2026-04": ("1", "SGD"), "2026-06": "period_not_closed"},
         "waiting_for_data"),
        (Tickets(), {"2026-04": ("150.00", "SGD")}, "no_data"),  # nothing to compare with
        (Tickets(), {"2026-02": ("560.00", "SGD"), "2026-04": ("150.00", "USD")}, "no_data"),
    ],
)  # fmt: skip
def test_every_outcome_that_is_not_a_measurement(tickets, months, status):
    record = measure(PROPOSAL, tickets, Costs(months), TODAY)
    assert record["status"] == status
    assert "actual_monthly" not in record


def test_an_estimate_in_another_currency_gets_no_ratio():
    proposal = {**PROPOSAL, "draft": {**PROPOSAL["draft"], "currency": "USD"}}
    costs = Costs({"2026-02": ("560.00", "SGD"), "2026-04": ("150.00", "SGD")})
    record = measure(proposal, Tickets(), costs, TODAY)
    assert record["status"] == "measured" and "realisation_pct" not in record
    assert "no ratio" in record["note"]


def test_the_job_skips_finished_records_and_keeps_waiting_ones_up_to_date(monkeypatch):
    store = Store()
    store.save_proposal({**PROPOSAL["draft"], "proposal_id": "PRO-1", "recommendation_id": "R"},
                        request_id="r", thread_id="t", user_id="u")  # fmt: skip
    store.update_proposal("PRO-1", status="submitted", ticket_key="OPS-1")
    proposal = store.get_proposal("PRO-1")
    assert proposal["draft"]["resource_id"] == "vol-gen-scratch"
    tickets = Tickets("Open", None)
    costs = Costs({"2026-02": ("560.00", "SGD"), "2026-04": ("150.00", "SGD")})
    assert run(store, tickets, costs, TODAY).counts == {"waiting_for_change": 1}
    tickets.value = ("Done", "2026-03-10")
    assert run(store, tickets, costs, TODAY).counts == {"measured": 1}
    assert run(store, tickets, costs, TODAY).counts == {}  # measured once, kept
    (saved,) = store.realisations()
    assert saved["actual_monthly"] == "456.56" and saved["fact_ids"]


def test_end_to_end_from_submitted_draft_to_measured_saving(gold_path, tmp_path):
    """On the synthetic data: the volume's cost does not change after the 'change'
    (the data is fixed), so the measured saving is about zero: the report shows the
    estimate was not realised, which is exactly what this check is for."""
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
    }
    with TestClient(create_served_app(env)) as client:

        def login(user):
            token = client.post("/demo/login", json={"user_id": user}).json()["access_token"]
            return {"Authorization": f"Bearer {token}"}

        ravi = login("ravi.kumar")
        question = {"question": "How can we save money on PRJ-0103?"}
        waiting = client.post("/v1/questions", json=question, headers=ravi).json()
        client.post(f"/v1/threads/{waiting['thread_id']}/review", json={"action": "submit"},
                    headers=ravi)  # fmt: skip
        runtime = client.app.state.runtime
        (ticket,) = runtime.tickets.all()
        runtime.tickets.resolve(ticket.proposal_id, "2026-03-10")

        from finops_agent.query_service.executor import DuckDBExecutor
        from finops_agent.query_service.service import QueryService

        executor = DuckDBExecutor(gold_path)
        try:
            run(runtime.store, runtime.tickets, QueryService(executor), TODAY)
        finally:
            executor.close()

        assert client.get("/v1/admin/savings", headers=ravi).status_code == 403
        report = client.get("/v1/admin/savings", headers=login("ada.admin")).json()
        (item,) = report["items"]
        assert item["status"] == "measured" and item["ticket_key"] == ticket.key
        assert (item["baseline_period"], item["measured_period"]) == ("2026-02", "2026-04")
        assert Decimal(item["baseline_cost"]) > 0 and Decimal(item["measured_cost"]) > 0
        assert abs(Decimal(item["actual_monthly"])) < Decimal("50")
        assert Decimal(item["realisation_pct"]) < 10
        assert len(item["query_ids"]) >= 2 and len(item["fact_ids"]) == 2
        assert report["totals_by_currency"]["SGD"]["count"] == "1"


def test_the_stand_in_tickets_persist_and_resolve(tmp_path):
    from finops_agent.ticketing.factory import tracker_for

    url = str(tmp_path / "tickets.db")
    first = tracker_for(url)
    first.create_or_get(proposal_id="PRO-9", project_id="P", summary="s", description={},
                        assignee="a", reporter="r")  # fmt: skip
    second = tracker_for(url)  # another process, after a restart
    assert second.resolution("PRO-9") == ("Open", None)
    second.resolve("PRO-9", "2026-03-10")
    assert tracker_for(url).resolution("PRO-9") == ("Done", "2026-03-10")
    with pytest.raises(KeyError):
        second.resolve("PRO-0", "2026-03-10")
    with pytest.raises(ValueError):
        second.resolve("PRO-9", "2026-03-10", status="Closed")
    assert isinstance(second, TicketTracker)
    assert realisation.month_of(date(2026, 3, 9)) == "2026-03"
