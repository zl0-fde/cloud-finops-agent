"""Replays the worked examples on the local stack.

    python -m finops_agent.runtime.demo

Everything runs on this machine: synthetic data in DuckDB, synthetic policies in
an in-memory index, MCP tool calls in process, scripted models. No cloud
resource and no model API is used.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path

from finops_agent.identity.seed import (
    ADMIN,
    CLOUD_ENGINEER,
    DEPARTMENT_MANAGER,
    FINANCE_ANALYST,
    PROJECT_OWNER,
    DemoUser,
)
from finops_agent.runtime.local import LocalRuntime, build_local_runtime
from finops_agent.runtime.service import AgentResponse
from finops_agent.synthetic.gold import GoldConfig, build_gold
from finops_agent.synthetic.scenarios import (
    COST_BASIS,
    CREDIT,
    CRITICAL_RESOURCE,
    ENDING_PROJECT,
    UNCLOSED_MONTH,
)

DEFAULT_GOLD = Path("build/gold/demo.duckdb")
Printer = Callable[[str], None]


def _show(out: Printer, user: DemoUser, question: str, response: AgentResponse) -> None:
    out(f"\n  {user.user_id} ({user.note}) asks: {question}")
    models = " -> ".join(f"{call['node']}[{call['role']}]" for call in response.model_calls)
    tools = " -> ".join(f"{call['tool']}:{call['status']}" for call in response.tool_calls)
    out(f"  models: {models or '-'}")
    out(f"  tools:  {tools or '-'}")
    out(f"  status: {response.status}" + (f" / {response.outcome}" if response.outcome else ""))
    if response.clarification:
        out(f"  asks back: {response.clarification['question']}")
        for index, item in enumerate(response.clarification["candidates"], start=1):
            out(
                f"    {index}. {item['project_id']} {item['project_name']} "
                f"- {item['institution_name']}"
            )
    if response.answer:
        for line in response.answer.splitlines():
            out(f"  | {line}")


def _ask(out: Printer, runtime: LocalRuntime, user: DemoUser, question: str) -> AgentResponse:
    response = runtime.service.ask(runtime.token_for(user), question)
    _show(out, user, question, response)
    return response


def run(gold_path: Path, out: Printer = print) -> None:
    if not gold_path.exists():
        out(f"Building synthetic Gold data at {gold_path} ...")
        build_gold(gold_path, GoldConfig.small())

    out(f"\n== 1. Two cost bases, one project (today is {COST_BASIS.as_of}) ==")
    with build_local_runtime(gold_path, as_of=COST_BASIS.as_of) as runtime:
        _ask(
            out,
            runtime,
            FINANCE_ANALYST,
            f"How much was the bill for the {COST_BASIS.project_name} project in July 2025?",
        )
        _ask(
            out, runtime, PROJECT_OWNER, f"How much did {COST_BASIS.project_id} spend in July 2025?"
        )

        out("\n== 2. Two projects share a name: ask, then resume the same thread ==")
        question = f"How much did the {COST_BASIS.project_name} project cost in July 2025?"
        waiting = _ask(out, runtime, ADMIN, question)
        reply = "the Northpoint one"
        resumed = runtime.service.reply(runtime.token_for(ADMIN), waiting.thread_id, reply)
        _show(out, ADMIN, f"(reply) {reply}", resumed)

        out("\n== 3. A project outside the caller's scope ==")
        _ask(
            out,
            runtime,
            DEPARTMENT_MANAGER,
            f"How much did {COST_BASIS.project_id} spend in July 2025?",
        )

    out(f"\n== 4. A credit that looks like a usage drop (today is {CREDIT.as_of}) ==")
    with build_local_runtime(gold_path, as_of=CREDIT.as_of) as runtime:
        question = f"Why was {CREDIT.project_name} cheaper in May than in April?"
        _ask(out, runtime, DEPARTMENT_MANAGER, question)
        out("\n  Same question, but the model's first draft blames usage:")
        runtime.sonnet.queue_fault("compose_answer", "ignore_credit")
        response = _ask(out, runtime, DEPARTMENT_MANAGER, question)
        first = response.validation["attempts"][0]["violations"]
        out(f"  first draft rejected for: {', '.join(item['code'] for item in first)}")

    out(f"\n== 5. Asking for last month before it is closed (today is {UNCLOSED_MONTH.as_of}) ==")
    with build_local_runtime(gold_path, as_of=UNCLOSED_MONTH.as_of) as runtime:
        _ask(out, runtime, DEPARTMENT_MANAGER, f"How much did {CREDIT.project_id} cost last month?")

    out("\n== 6. A policy that changed between versions (today is 2026-06-22) ==")
    with build_local_runtime(gold_path, as_of="2026-06-22") as runtime:
        _ask(out, runtime, DEPARTMENT_MANAGER, "Who must approve a Savings Plan purchase?")
        _ask(
            out,
            runtime,
            DEPARTMENT_MANAGER,
            "Who had to approve a Savings Plan purchase in June 2025?",
        )

        out(
            "\n== 7. Why did it change, and can we optimize it? (supervisor + three specialists) =="
        )
        _ask(
            out,
            runtime,
            CLOUD_ENGINEER,
            f"Why did {CRITICAL_RESOURCE.project_name} cost go up last month and how can we "
            "optimize it?",
        )
        _ask(out, runtime, CLOUD_ENGINEER, f"How can we save money on {ENDING_PROJECT.project_id}?")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gold", type=Path, default=DEFAULT_GOLD)
    run(parser.parse_args().gold)


if __name__ == "__main__":
    main()
