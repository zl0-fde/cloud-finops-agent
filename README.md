# FinOps Agent

A question-answering and optimization agent for healthcare-group cloud costs. It answers "how much did project X spend", "why did it go up and what can we do about it", and "what does the policy say". Optimization suggestions open a ticket only after a human confirms them.

This repository is an **offline build** of a production FinOps agent architecture on AWS: every cloud component has a local stand-in with the same interface, so the whole system runs and is tested on one machine. The data and policy documents are synthetic. By default the models are scripted (no model API, no cost); adapters for the Claude API (`FINOPS_MODEL_PROVIDER=anthropic`) and Amazon Bedrock (`bedrock`) are included, see `.env.example`.

## Quick start

Requires Python 3.11+. Run from the project root; no cloud credentials are needed.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m finops_agent.synthetic --small
.\.venv\Scripts\python.exe -m finops_agent.runtime.demo
.\.venv\Scripts\python.exe -m finops_agent.evals
.\.venv\Scripts\python.exe -m pytest
```

- `finops_agent.synthetic`: generates the synthetic Gold data (DuckDB) under `build/gold/`.
- `finops_agent.runtime.demo`: 7 scenarios: two cost bases for one project, two projects sharing a name, a project outside the caller's scope, a credit that looks like a usage drop, last month asked before it is closed, a policy that changed between versions, and a combined analysis.
- `finops_agent.evals`: offline evaluation (Golden Set, retrieval ablation, authorization-bypass and injection cases). The report is written to `build/evals/report.json`; the exit code is 1 if the release gate fails.

## Architecture at a glance

```text
token (JWT, RS256) → AgentService (verify signature, redact, bind thread to user, re-authorize on resume)
  → LangGraph main graph: authenticate → input_guardrail → understand (triage) → validate (period, cost basis, project)
      → (clarify: ask a follow-up) → plan → execute_tools → merge_evidence → analyze → validate_evidence
      → risk_check → response_guardrail → (proposal → review: human confirmation) → audit
  → Tool gateway (MCP; role allowlist, error classification, bounded retries, audit)
      ├─ Query service (semantic catalog + SQL builder → DuckDB; Athena in production)
      ├─ Retrieval service (filter → BM25 + vector → RRF → rerank)
      └─ Fake Jira (the only write tool; deduplicated by proposal_id)
  Side channels: SQLite (tasks, evidence, audit, proposals; Postgres in production), OpenTelemetry traces, version bundle
```

- Simple data lookup: triage (Haiku role) → the cost analysis agent queries once → the Haiku role writes the answer.
- Policy questions: the policy agent can only retrieve, and the answer must cite the document ID and version.
- Optimization questions: the Supervisor dispatches the cost, optimization, and policy specialists in rounds, and tool calls within a round run in parallel. Business rules in code decide whether an action is feasible and worthwhile. Candidates that can be submitted become drafts, and a ticket is opened only after a human submits.
- Every amount in an answer must map to a fact ID and state its cost basis and period. If validation fails, the answer is rewritten once; if it fails again, only a table of numbers or the source passages are returned.

See [Architecture](docs/architecture.md) for details.

## Local stand-ins

| Production component | Local stand-in | Production adapter |
|---|---|---|
| Athena + S3 Gold | DuckDB + synthetic data | `query_service/athena.py` |
| Claude (Haiku / Sonnet) | `ScriptedReasoner` (rule-based, can inject errors) | `agents/bedrock.py`, `agents/anthropic_api.py` |
| Cohere Embed | Hashed vectors | `retrieval_service/bedrock_embedder.py` |
| gte reranker model | Lexical scoring rules | — |
| OpenSearch | In-process BM25 + vector index | — |
| AgentCore Gateway / Runtime / Identity | MCP gateway, FastAPI, local key pair | `runtime/agentcore_entry.py` |
| RDS Postgres / DynamoDB | SQLite | Same SQLAlchemy tables; `persistence/dynamodb.py` |
| CloudWatch / X-Ray | OpenTelemetry in-memory exporter | — |

- Checks and prompts were tuned on real Claude Sonnet 4.6 answers on Bedrock; comments that cite "Claude Sonnet 4.6 on Bedrock" refer to those cases.
- `retrieval_service/prebuilt/` ships a prebuilt index of the synthetic policies, SOPs and catalogues and of public AWS, Azure and FinOps Foundation pages.
- AWS side: AgentCore Runtime entry (`runtime/agentcore_entry.py`), DynamoDB store (`persistence/dynamodb.py`), and a Terraform baseline in `infra/terraform/` (KMS, S3, Athena workgroup, CloudWatch logs).

## API

`finops_agent.api.app.create_app(runtime_factory)`; every endpoint except the health check requires a bearer token.

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Health check |
| `GET /v1/versions` | Current version bundle |
| `POST /v1/questions` | Ask a question |
| `POST /v1/questions/stream` | Ask a question; SSE stream of each step's progress and the result |
| `POST /v1/threads/{id}/reply` | Answer a follow-up question |
| `POST /v1/threads/{id}/review` | Submit or discard a proposal draft |
| `GET /v1/tasks/{id}` | Task, evidence, and audit trail (owner or admin) |

## What offline testing cannot verify

- Quality of a real model's tool selection and answer writing: the model is scripted, so the evals show that the flow, validation, and permissions follow the rules.
- Real retrieval, embedding, and reranking quality; real latency and cost.
- Actual behavior of the managed runtime, Gateway, Identity, and CloudWatch.
- A real LLM-as-Judge (only the metric code for agreement rate, weighted kappa, and miss rate exists).

## Layout

```text
finops_agent/
  contracts/          Pydantic models exchanged between services
  synthetic/          Synthetic Gold data and failure scenarios
  query_service/      Semantic catalog, SQL builder, executor, query service, MCP server
  retrieval_service/  Document parsing, chunking, indexing, retrieval, reranking, synthetic policy documents, MCP server
  ticketing/          Fake Jira
  tools/              MCP tool gateway
  agents/             Model interface, prompts, scripted model, Bedrock adapter
  checks/             Input/output checks, evidence and citation validation, business rules
  graph/              Main graph, state, proposal drafts
  identity/           JWT verification, permission table
  persistence/        Tasks, evidence, audit, proposals
  observability/      Traces and usage
  runtime/            Service entry point, local assembly, demo, version bundle, managed-runtime adapter
  api/                FastAPI
  evals/              Offline evaluation
tests/
docs/                 Architecture, business scenarios, query enhancement
```


## License

MIT. See [LICENSE](LICENSE).
