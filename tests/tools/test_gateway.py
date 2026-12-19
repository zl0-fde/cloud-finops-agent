import os
import sys

import pytest
from mcp.server.fastmcp import FastMCP

from finops_agent.clock import fixed_clock
from finops_agent.identity.directory import CallerAuthenticator, PermissionDirectory
from finops_agent.identity.seed import (
    ADMIN,
    DEPARTMENT_MANAGER,
    FINANCE_ANALYST,
    NO_ACCESS,
    PROJECT_OWNER,
    seed_access,
)
from finops_agent.identity.tokens import LocalIssuer
from finops_agent.persistence.store import Store, create_store_engine
from finops_agent.query_service.mcp_server import build_query_server
from finops_agent.synthetic.scenarios import COST_BASIS
from finops_agent.tools import gateway as gateway_module
from finops_agent.tools.gateway import (
    Caller,
    GatewayNotStarted,
    InMemoryEndpoint,
    StdioEndpoint,
    ToolCall,
    ToolGateway,
)

JULY = {
    "metric": "billed_cost",
    "period_start": COST_BASIS.period,
    "period_end": COST_BASIS.period,
    "filters": {"project_id": [COST_BASIS.project_id]},
}


@pytest.fixture(scope="module")
def stack(query_service):
    store = Store()
    seed_access(store)
    issuer = LocalIssuer()
    authenticator = CallerAuthenticator(issuer.verifier(), PermissionDirectory(store))
    server = build_query_server(query_service, authenticator, fixed_clock(COST_BASIS.as_of))
    gateway = ToolGateway({"query": InMemoryEndpoint(server)}, store=store, backoff_seconds=0)
    with gateway:
        yield gateway, issuer, store


def caller(issuer, user, request_id="req-gw") -> Caller:
    return Caller(issuer.issue(user.user_id, user.groups), user.user_id, request_id)


def test_each_role_sees_only_its_tools(stack):
    gateway, _, _ = stack
    assert [spec["name"] for spec in gateway.tool_specs("cost_analysis")] == [
        "compare_periods",
        "data_availability",
        "explain_allocation",
        "query_cost",
    ]
    assert [spec["name"] for spec in gateway.tool_specs("intake")] == [
        "data_availability",
        "resolve_project",
    ]
    assert gateway.tool_specs("unknown_role") == []
    # No tool takes a user, a scope or a date: those are not the model's to set.
    for spec in gateway.tool_specs("cost_analysis"):
        properties = set(spec["input_schema"]["properties"])
        assert not properties & {"user_id", "principal", "scope", "as_of", "role", "token"}


def test_scope_follows_the_token_not_the_arguments(stack):
    gateway, issuer, _ = stack
    call = ToolCall("c-1", "query_cost", JULY)
    finance = gateway.call("cost_analysis", call, caller(issuer, FINANCE_ANALYST))
    owner = gateway.call("cost_analysis", call, caller(issuer, PROJECT_OWNER))
    other = gateway.call("cost_analysis", call, caller(issuer, DEPARTMENT_MANAGER))

    assert finance.ok and owner.ok
    assert "NCH-DIGI" in finance.payload["provenance"]["scope_applied"]
    assert COST_BASIS.project_id in owner.payload["provenance"]["scope_applied"]
    assert (other.status, other.category) == ("denied", "stop")
    assert other.payload["facts"] == []


def test_calls_without_a_valid_identity_are_denied(stack):
    gateway, issuer, _ = stack
    call = ToolCall("c-2", "query_cost", JULY)
    forged = gateway.call("cost_analysis", call, Caller("forged.token.value", "ada.admin", "r"))
    assert (forged.status, forged.payload["error_code"]) == ("denied", "unauthenticated")
    unknown = gateway.call("cost_analysis", call, caller(issuer, NO_ACCESS))
    assert (unknown.status, unknown.payload["error_code"]) == ("denied", "not_authorized")
    stranger = LocalIssuer()
    other_idp = Caller(stranger.issue(ADMIN.user_id, ADMIN.groups), ADMIN.user_id, "r")
    assert gateway.call("cost_analysis", call, other_idp).status == "denied"


def test_allow_list_and_unknown_tools_stop_the_agent(stack):
    gateway, issuer, _ = stack
    admin = caller(issuer, ADMIN)
    blocked = gateway.call(
        "cost_analysis", ToolCall("c-3", "resolve_project", {"text": "x"}), admin
    )
    assert (blocked.status, blocked.category, blocked.attempts) == ("tool_not_allowed", "stop", 0)
    unknown = gateway.call("cost_analysis", ToolCall("c-4", "run_sql", {"sql": "SELECT 1"}), admin)
    assert (unknown.status, unknown.category) == ("unknown_tool", "stop")


def test_bad_arguments_are_correctable(stack):
    gateway, issuer, _ = stack
    admin = caller(issuer, ADMIN)
    wrong_value = gateway.call(
        "cost_analysis", ToolCall("c-5", "query_cost", {**JULY, "period_start": "July"}), admin
    )
    assert (wrong_value.status, wrong_value.category) == ("invalid_request", "correctable")
    assert "July" not in (wrong_value.message or "")  # the message names fields, not values
    wrong_type = gateway.call(
        "cost_analysis", ToolCall("c-6", "query_cost", {**JULY, "top_n": "many"}), admin
    )
    assert (wrong_type.status, wrong_type.category) == ("invalid_request", "correctable")


def test_independent_calls_run_together_and_keep_their_order(stack):
    gateway, issuer, _ = stack
    outcomes = gateway.call_many(
        "intake",
        [
            ToolCall("c-7", "resolve_project", {"text": COST_BASIS.project_id}),
            ToolCall("c-8", "data_availability", {}),
        ],
        caller(issuer, ADMIN),
    )
    assert [(item.call_id, item.status) for item in outcomes] == [("c-7", "ok"), ("c-8", "ok")]


def test_every_call_is_audited_without_the_token(stack):
    gateway, issuer, store = stack
    who = caller(issuer, FINANCE_ANALYST, request_id="req-audit")
    gateway.call("cost_analysis", ToolCall("c-9", "query_cost", JULY), who)
    gateway.call("cost_analysis", ToolCall("c-10", "run_sql", {}), who)
    events = store.audit_for("req-audit")
    assert [(event["detail"]["tool"], event["detail"]["status"]) for event in events] == [
        ("query_cost", "ok"),
        ("run_sql", "unknown_tool"),
    ]
    assert events[0]["user_id"] == FINANCE_ANALYST.user_id
    assert events[0]["detail"]["query_ids"]
    assert who.access_token not in str(events)


def test_tools_convert_to_langchain_tools_for_model_binding(stack):
    gateway, _, _ = stack
    names = sorted(tool.name for tool in gateway.langchain_tools("cost_analysis"))
    assert names == ["compare_periods", "data_availability", "explain_allocation", "query_cost"]


def test_gateway_must_be_started():
    gateway = ToolGateway({}, store=Store())
    with pytest.raises(GatewayNotStarted):
        gateway.tool_specs("intake") or gateway.call(
            "intake", ToolCall("c", "x", {}), Caller("t", "u", "r")
        )


# ---------------------------------------------------------- retries and writes


def flaky_server(failures: dict[str, int]) -> FastMCP:
    server = FastMCP("flaky")

    @server.tool()
    def throttled_then_ok() -> dict:
        """Fails with a retryable code a set number of times, then succeeds."""
        failures["read"] -= 1
        if failures["read"] >= 0:
            return {"status": "error", "error_code": "throttled", "message": "slow down"}
        return {"status": "ok"}

    @server.tool()
    def create_record() -> dict:
        """A write that times out on the first attempt."""
        failures["write_calls"] += 1
        return {"status": "error", "error_code": "timeout", "message": "no reply"}

    @server.tool()
    def broken() -> dict:
        """Raises inside the tool."""
        raise RuntimeError("bug with a secret: hunter2")

    return server


@pytest.fixture
def flaky(monkeypatch):
    failures = {"read": 2, "write_calls": 0}
    monkeypatch.setattr(gateway_module, "WRITE_TOOLS", frozenset({"create_record"}))
    allow = {"tester": frozenset({"throttled_then_ok", "create_record", "broken"})}
    gateway = ToolGateway(
        {"flaky": InMemoryEndpoint(flaky_server(failures))},
        store=Store(),
        allowlist=allow,
        max_retries=2,
        backoff_seconds=0,
    )
    with gateway:
        yield gateway, failures


WHO = Caller("token", "u-1", "req-flaky")


def test_retryable_errors_are_retried_a_limited_number_of_times(flaky):
    gateway, failures = flaky
    outcome = gateway.call("tester", ToolCall("c-1", "throttled_then_ok", {}), WHO)
    assert (outcome.status, outcome.attempts) == ("ok", 3)

    failures["read"] = 10
    outcome = gateway.call("tester", ToolCall("c-2", "throttled_then_ok", {}), WHO)
    assert (outcome.status, outcome.category, outcome.attempts) == ("error", "retryable", 3)


def test_writes_are_not_retried_blindly(flaky):
    gateway, failures = flaky
    outcome = gateway.call("tester", ToolCall("c-3", "create_record", {}), WHO)
    assert outcome.attempts == 1
    assert failures["write_calls"] == 1


def test_tool_crash_is_reported_without_its_message(flaky):
    gateway, _ = flaky
    outcome = gateway.call("tester", ToolCall("c-4", "broken", {}), WHO)
    assert (outcome.status, outcome.category) == ("error", "stop")
    assert "hunter2" not in (outcome.message or "")


# ------------------------------------------------- a real process boundary


def test_query_server_runs_as_a_separate_process_over_stdio(gold_path, tmp_path):
    issuer = LocalIssuer()
    key_path = tmp_path / "idp-public.pem"
    key_path.write_bytes(issuer.public_key_pem())
    store_path = tmp_path / "store.sqlite"
    store = Store(create_store_engine(store_path))
    seed_access(store)

    env = {
        **os.environ,
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(store_path),
        "FINOPS_JWT_PUBLIC_KEY_PATH": str(key_path),
        "FINOPS_JWT_KEY_ID": issuer.key_id,
        "FINOPS_AS_OF": COST_BASIS.as_of,
    }
    endpoint = StdioEndpoint(sys.executable, ("-m", "finops_agent.query_service.mcp_server"), env)
    with ToolGateway({"query": endpoint}, store=store) as gateway:
        call = ToolCall("c-1", "query_cost", JULY)
        allowed = gateway.call("cost_analysis", call, caller(issuer, PROJECT_OWNER))
        denied = gateway.call("cost_analysis", call, caller(issuer, DEPARTMENT_MANAGER))
    totals = {fact["name"]: fact["value"] for fact in allowed.payload["facts"]}
    assert totals["total billed_cost"] == str(COST_BASIS.billed_total)
    assert totals["total effective_cost"] == str(COST_BASIS.effective_total)
    assert denied.status == "denied"
