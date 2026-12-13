# Architecture

This document describes how the agent is built and how a request flows through it.

## 1. How a request flows

1. **Entry** (`runtime/service.py`): verifies the JWT (RS256: signature, issuer, audience, expiry); strips secrets and national ID numbers from the question before it enters the graph; keys the thread as "user ID / thread_id", so someone else who obtains a thread_id cannot resume it; re-checks the permission table when a paused thread resumes.
2. **authenticate**: looks up the permission table using the verified user ID and groups to get the role and data scope, and writes them to `State.auth`. The model can see the scope but cannot change it.
3. **input_guardrail**: length check; suspected prompt injection is only flagged, not blocked, because the data scope is enforced at the tool layer.
4. **understand**: triage (Haiku role) only classifies and copies parameters verbatim; output that fails the schema or is uncertain goes to the Sonnet role.
5. **validate**: period, cost basis, and project are all resolved by code. A project is accepted only on a unique exact match; otherwise up to 5 candidates are listed as a follow-up question. A missing period also triggers a follow-up (the `clarify` node pauses with `interrupt`).
6. **plan / execute_tools**:
   - Simple lookups and cost changes: the cost analysis agent queries once;
   - Policy questions: the policy agent retrieves;
   - Optimization questions: the Supervisor dispatches specialists in rounds. Specialists in the same round do not depend on each other, so all their tool calls are combined into one parallel batch; anything that needs the previous round's results (the policy check waits for the candidate actions) goes to the next round. At most 3 rounds, 8 tool calls overall, and 6 per specialist.
7. **merge_evidence**: merges the tool results into a single body of evidence: facts (numbers with fact IDs), cost-basis comparisons, change breakdowns, one-off items, retrieved passages, and business-rule verdicts. Retrieved passages that read like instructions are dropped and flagged.
8. **analyze / validate_evidence**: the model writes the answer from the evidence and code validates it item by item. On failure the answer is rewritten once; if it fails again, only a table of numbers or the source passages are returned. Validation covers:
   - every amount must equal the fact cited right after it;
   - the cost basis and period must be stated;
   - when the two cost bases differ by more than 10%, both numbers must be given;
   - when credits account for 30% or more of a change, the answer must say they are one-off;
   - policy citations must include a version, and it must be a version that was retrieved;
   - an optimization candidate must quote the verdict given by the rules verbatim.
9. **risk_check → proposal → review**: when there is a candidate that can be submitted, code writes a proposal draft and the thread pauses for human review. After it is submitted, code calls the fake Jira as the reviewer to open the ticket, deduplicated by proposal_id.
10. **response_guardrail / audit**: the output is redacted once more, and the data-through month, query IDs, and citation sources are attached; the task, evidence references, and audit trail are persisted.

## 2. Module responsibilities

| Module | Responsible for | Not responsible for |
|---|---|---|
| `query_service/` | Semantic catalog, SQL building, parameter binding, injecting data scope by identity, closed months, cost-basis comparison, change breakdown | Does not understand natural language |
| `retrieval_service/` | Ingestion (chunking, metadata, incremental by hash, switching the alias after the candidate index is validated), filtering by permission and effective date, BM25 + vector, RRF, reranking | Does not generate answers |
| `tools/gateway.py` | MCP connections, role allowlist, putting identity into request metadata, error classification, bounded retries (write tools are not retried), audit | Does not decide business permissions |
| `agents/` | Model interface, which model role each node uses, prompts (versioned), scripted model, Bedrock adapter | Does not execute tools |
| `checks/` | Input/output checks, answer validation, citation validation, business rules | — |
| `graph/` | Main graph, state, proposal drafts | Does not access data directly |
| `ticketing/` | Fake Jira: the only write tool | Does not change any cloud resource |
| `observability/` | One trace per request, one span per node, model call, and tool call; token and latency totals per step | Does not record raw tokens, questions, or answers |
| `evals/` | Golden Set, four layers evaluated separately, retrieval ablation, authorization-bypass and injection cases, judge calibration metrics | Cannot evaluate a real model |

## 3. Permissions

- **Identity**: only the verified token is trusted; saying "I am the CFO" in the question has no effect.
- **Data scope**: the query service and the retrieval service each look up the permission table with the token and inject the scope on the server side. Tool signatures have no user, role, or department parameters; extra ones passed by the model are ignored.
- **Documents**: filtered first by role (restricted documents go only to finance and admins) and business unit, then ranked.
- **Tools**: each agent role can call only the tools on its own allowlist; the ticket-opening role is for code only and the model cannot call it.
- **Write operations**: there is no tool that writes to cloud resources. The only write is opening a ticket after a human confirms.

## 4. Persistence and recovery

- LangGraph checkpoints (local SQLite): after a follow-up or review pause, resume with the same thread_id.
- Business tables (SQLAlchemy, local SQLite; switch the connection string to use Postgres): permissions, users' default cost basis, tasks, evidence references, audit, proposals (draft, status, edit history, ticket number).
- Version bundle: the versions of the prompts, model, semantic catalog, index, embedding model, reranking model, and business rules, plus a `bundle_id`, recorded on every answer and task.

## 5. What offline testing cannot verify

- How well a real model selects tools and writes answers;
- How well real retrieval, embedding, and reranking models perform;
- Actual behavior, latency, and cost of managed services.
