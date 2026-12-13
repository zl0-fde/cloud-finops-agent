# Cost Analysis Query Capability Enhancement Plan

Date: 2026-10-25.

Status (updated 2026-12-13): **partly implemented.** This plan was written before the rebuild. The rebuild implemented the answerability checks (P0), the versioned capability catalog with structured requests (P1) and Option A (semantic compilation to parameterized SQL). Option B, model-generated SQL, is deliberately not implemented: the model never writes SQL. P2 to P4 have not started. Section 1 describes the code as it is now; the rest of the document is the original plan.

## 1. Current implementation and objective

Current path: triage (`understand`) → validate period, cost basis and project, or ask a follow-up (`clarify`) → `plan` → the cost analysis specialist chooses a tool and fills a typed request → the tool gateway checks the role allowlist → the query service compiles the request against the semantic catalog → parameterized SQL → facts with IDs → the answer must cite them.

| Component | Current behavior | Implication |
|---|---|---|
| [graph/workflow.py](../finops_agent/graph/workflow.py) | `understand` classifies intent; `validate` resolves the period, cost basis and project and routes to `clarify` when they are ambiguous. Specialists run bounded tool loops with call budgets. | Ambiguity and missing scope are handled before any query runs. |
| [contracts/query.py](../finops_agent/contracts/query.py) | `QuerySpec` (metric, period range, up to 3 group-by dimensions, filters, top N) and `CompareSpec` (two periods, cost basis, breakdown). The model fills these; it never sees SQL. | New analyses are new request fields or tools, validated by Pydantic. |
| [query_service/catalog.yaml](../finops_agent/query_service/catalog.yaml) | Versioned semantic catalog: the only metrics, dimensions and datasets a query may use; cheaper pre-aggregates are preferred. | This is the "capability catalog" of section 5. |
| [query_service/builder.py](../finops_agent/query_service/builder.py) | Compiles a request to SQL with bound parameters and injects the caller's data scope on the server side. | Option A (section 7.2) in its basic form. |
| [query_service/guard.py](../finops_agent/query_service/guard.py) | Parses the SQL with sqlglot and allows exactly one SELECT on allowlisted tables; checks that it transpiles to the Athena dialect. | A last check on generated SQL, not a replacement for scope injection. |
| [query_service/service.py](../finops_agent/query_service/service.py) | `data_availability`, unclosed months reported as such, two cost bases, change decomposition, later adjustments. Amounts are `Decimal`. | "Missing data" and "period not closed" are explicit outcomes, not template misses. |
| [query_service/athena.py](../finops_agent/query_service/athena.py) | Production executor: Athena dialect, execution parameters, timeout and cancel. Tested only with a fake client. | Real accounts and views still need acceptance checks. |
| [tools/gateway.py](../finops_agent/tools/gateway.py) | Role allowlist, error classification, bounded retries, audit of every call. | Any new query path goes through the same gateway. |

Objective: answer more business questions correctly with evidence, reduce engineering effort for recurring new analyses, and explain why unsupported requests cannot be answered.

## 2. Three query-generation approaches and hybrid use

There is no universal industry taxonomy with a fixed number of Text-to-SQL approaches. This classification groups current engineering patterns by how final SQL is produced. Natural-language querying and conversational analytics are also common product terms. These approaches can coexist.

| Approach | Request path | What is predefined? | Main limitation |
|---|---|---|---|
| **1. Existing query or parameterized template** | Natural language → identify a supported query → extract/validate parameters → execute existing SQL | Query structure, parameter contract, and calculation | Genuinely different analysis requires another capability or query path. |
| **2. Structured semantic request compiled into SQL** | Natural language → model proposes metrics, dimensions, filters, and sorting → program validates and compiles SQL | Metric definitions, relationships, supported operations, and compilation rules | Requests must fit the semantic model and compiler. |
| **3. Context-grounded model SQL generation** | Natural language + selected schema, definitions, relationships, and examples → model writes SQL → validation and controlled execution | Governed context, generation constraints, and execution controls | Broader expression demands more correctness evaluation and failure handling. |

For “What was each department's cloud cost last month?”:

1. **Template reuse:** select an existing monthly department-cost query and bind the month.
2. **Semantic compilation:** propose metric=cloud_cost, group_by=department, period=previous_month; the compiler resolves formulas, joins, and SQL.
3. **Model generation:** provide relevant billing schema and definitions; the model writes a new SQL statement.

These are illustrative interfaces, not current project APIs. Approach 2 supports new combinations without a full SQL template for every combination. In approach 3, an example is reference material; modified SQL does not inherit its verification status.

RAG, fine-tuning, and agent orchestration are supporting techniques rather than mutually exclusive alternatives to these paths. RAG selects context; fine-tuning changes model behavior; orchestration coordinates discovery, generation, checks, and bounded correction. A semantic layer can also ground model-written SQL, so its presence alone does not establish approach 2.

Looker illustrates approach 2: its conversational interface selects fields, filters, sorts, and limits, while Looker composes queries using LookML. AWS/Cisco describe approach 3 using domain-scoped schema, business rules, and examples. The AWS template-caching article describes a hybrid of approaches 1 and 3; see sections 7.4 and 10.

## 3. Diagnose failures before selecting an enhancement

| Category | Example | Response |
|---|---|---|
| Incorrect intent | A cost-increase investigation becomes a total-cost lookup. | Add representative phrasing, confusing counterexamples, and routing regression cases. |
| Ambiguous parameters/definitions | “Cost” does not specify effective versus amortized cost; project/year is unclear. | Parse a structured request and clarify. Defaults must be business-approved and visible. |
| Existing capability not exposed | Repository supports region grouping, but workflow only offers service grouping. | Expand permitted combinations and candidate arguments. |
| Missing query logic | Data exists, but tools cannot express a join or window calculation. | Add reusable tools for recurring needs; evaluate controlled generation for valuable exploratory questions. |
| Missing data | Unit cost is requested without transaction-volume data. | Explain the missing source; add data or involve an analyst. SQL cannot replace absent data. |
| Insufficient access | User requests another business unit's costs. | Deny or direct to access requests; never broaden the query. |
| Database/tool failure | Timeout, connection failure, or unavailable results. | Return actionable errors; retry within budget. Missing results are not zero cost. |

Executable SQL and numbers traceable to tool output do not prove the original question was answered.

## 4. Add answerability and clarification decisions

Introduce request interpretation and capability checking with these proposed outcomes. API/LangGraph schemas remain implementation work.

- `ready`: parameters, definitions, data, and query capability are available.
- `needs_clarification`: project, period, cost basis, or another requirement needs confirmation.
- `missing_data`: a necessary source or field is unavailable.
- `unsupported_query`: the question is clear and data exists, but supported queries cannot express it.
- `denied`: access requirements are not met.

Use metric/dimension registries, required parameters, source coverage, allowed operations, and trusted authorization scope. Model-reported confidence is supplementary evidence, not sufficient authorization to execute.

Keep generic queries for explicitly supported general questions, not all unknown requests. When months are omitted, use an appropriate, documented business default or clarify. “Latest two months” cannot silently replace any requested period.

## 5. Maintain a capability catalog and verified examples

Document each capability's:

- Supported questions, limitations, and upstream evidence requirements.
- Parameters, required fields, types, allowed values, dimensions, and combination restrictions.
- Cost basis, currency, time grain, sources, and freshness.
- Representative phrasing, synonyms/resource mappings, and confusing counterexamples.
- Example arguments, expected tools, verified SQL/results, and definition versions.

For example, compare_cost_periods establishes differences and service contributions. It cannot independently establish waste, approve shutdowns, or calculate unit business cost without more evidence.

Start with version-controlled configuration and a small example set. As the catalog grows, evaluate capability filtering, keyword/vector retrieval, and reranking. High semantic similarity does not prove coverage; check metrics, scope, grain, operations, and filters.

Keep two SQL assets distinct:

1. **Executable templates/functions:** reuse verified logic with validated, bound parameters.
2. **Question–SQL examples:** guide generation; rewritten queries need their own checks.

## 6. First expand structured requests and deterministic construction

Let the model propose a constrained request, then validate it server-side and convert it to a `QuerySpec` or an existing tool.

Example: “Show EC2 amortized cost by month and region for Q3 2026.”

```json
{
  "status": "ready",
  "operation": "breakdown",
  "metric": "amortized_cost",
  "group_by": ["month", "region"],
  "service": "AmazonEC2",
  "months": ["2026-07", "2026-08", "2026-09"],
  "limit": 50
}
```

This is a **proposed format**, not the current contract. The model provides no credentials or execution identity and cannot authorize its business-unit scope. The backend binds and checks scope using trusted identity. Resolve periods using business calendars/timezones and verify source coverage for requested dimensions.

Extend metric definitions with formulas, sources, grain, currency, valid periods, allowed dimensions/relationships, defaults, and versions. Start with filtering, grouping, ranking, and existing period comparisons; add reusable operations as needed. An allowlisted group_by value does not create a missing source field.

Code composes SQL through supported operations and compilation rules. This is a lightweight semantic-query direction, not evidence that Looker, MetricFlow, or a complete semantic layer is deployed.

## 7. Evaluate controlled Text-to-SQL for remaining gaps

Retain proven tools and queries. **Option A corresponds to approach 2; Option B corresponds to approach 3.** Compare them on the same real unmet questions; each request need not run through both.

### 7.1 Entry conditions and scope

Pilot questions with demonstrated business value, clear definitions/parameters, authorized callers, and sufficient data. Check whether existing tools cover them, whether a new semantic combination suffices, or whether more expressiveness is needed.

Register extensions as governed Cost Analysis tools with existing budgets/audit controls. Query flexibility grants no permission to change resources. Recommendations remain advisory; actual changes follow human review, approval, and execution procedures.

### 7.2 Option A: structured request → semantic engine → SQL

```text
Natural language + available metric/dimension definitions
    → Model proposes a structured query request
    → Validate metrics, dimensions, periods, relationships, and access
    → Semantic query engine compiles SQL
    → Controlled execution and result checks
```

- Model selects metrics, dimensions, filters, and sorting; code applies predefined formulas and relationships.
- Extend the section 6 builder, or evaluate an engine against platform, SQL-dialect, and governance needs.
- Use for new combinations of defined metrics. Unsupported relationships/expressions require explicit rejection or more modeling; never silently substitute another metric.
- Looker's standard conversational query path illustrates this division. MetricFlow alone is a compiler component and still needs an upstream natural-language interface.

### 7.3 Option B: retrieve context → model generates SQL

Start with a few governed views, one dialect, and restricted operations.

| Step | Proposed implementation |
|---|---|
| 1. Confirm requirements/domain | Confirm metric, period, currency, grain, and sources. Clarify ambiguity; stop for missing data. |
| 2. Retrieve context | Filter by access/capability before selecting relevant views/columns, definitions, allowed joins, and verified examples. Do not supply the whole catalog. |
| 3. Generate SQL | Use a configurable Bedrock interface to return SQL, parameter values, referenced objects, and assumptions. Output structure grants no execution authority. |
| 4. Validate independently | Parse the target dialect's AST. Inspect all tables, columns, functions, subqueries/CTEs, and statement types. Allow only supported reads; check encoded metric, grain, and filter rules. |
| 5. Enforce identity/isolation | Use trusted backend identity and restricted roles. Enforce scope through views/database or an equivalently enforceable access layer. Neither a model-written business_unit filter nor AST rewriting alone establishes isolation. |
| 6. Limit execution | Bind values and allow identifiers only from governed objects. Use an appropriate Athena workgroup, timeouts/cancellation, per-query scan limits, result limits, and total budgets. |
| 7. Bound correction | Return sanitized feedback for repairable syntax/object errors. Revalidate every revision. Do not retry around denial or missing data. |
| 8. Check/explain results | Preserve query_id, cost basis/currency/period, data version, and results. Check encoded invariants and representative reconciliations. Explain actual evidence; empty is not zero. AST checks cannot prove every financial meaning. |
| 9. Trace/feedback | Record routing, context/definition versions, access-controlled SQL/parameter audits, validation outcomes, scans, latency, and correction counts. Feed human review and regressions. |

The current `guard.py` check (single read-only SELECT) is not this validator. LIMIT restricts returned rows, not bytes scanned; binding does not replace authorization.

Start with a versioned data dictionary and retrieval catalog; a knowledge graph is optional. Policy retrieval supports recommendation rules; SQL-context retrieval supports correct data/metric queries. They may share infrastructure, but their sources and purposes must stay explicit.

### 7.4 Hybrid reference: templates + dynamic generation

The AWS Architecture Blog article [Reducing Text2SQL latency with parameterized query templates](https://aws.amazon.com/blogs/architecture/reducing-text2sql-latency-with-parameterized-query-templates/), published August 12, 2026, describes a production hybrid of **approach 1 and approach 3**:

1. Retrieve parameterized templates by semantic similarity, optionally reranking candidates.
2. On a suitable match, extract/validate entities, bind parameters, and execute existing SQL.
3. If nothing matches or results do not sufficiently answer the question, use contextual model SQL generation.
4. Evaluate successful generated queries as candidates for generalization into reusable templates.

The cache stores query structures, not old answer values; execution still retrieves current data. It avoids repeated expensive SQL generation. Reported gains are deployment-specific, not forecasts for this project. This is one AWS-published architecture, not universal AWS product behavior.

**Proposed project adaptation:** preserve trusted templates for recurring analyses and a separately validated generation route for uncovered questions. Require business-definition review, result checks, scope checks, and regression cases before admitting generated queries to a shared catalog. Execution success is insufficient. Separate candidates from approved templates, version definitions, and invalidate/recheck after schema or metric changes. This admission policy is our proposal, not a claim about the article's implementation.

Apply answerability/authorization checks before either path. Missing data and access denial are not generation fallbacks. Similarity is a retrieval signal; verify coverage before reuse. Switch paths only when the alternative can address the original question within the same scope.

### 7.5 Comparison and release

Compare correct-answer coverage, monetary/definition consistency, clarification/rejection behavior, latency, cost, maintenance, and diagnosability. Neither architecture guarantees reliability by itself.

Sequence: offline fixed-snapshot comparison → analyst review of SQL/results → isolated restricted execution → limited pilot. Release query classes only after their acceptance checks pass. Outside accepted scope, require review or explicitly report unsupported requests. Live cloud use/deployment follows project authorization and production gates.

The following is the **proposed design**. The clarify, deny and missing-data branches, Approach 1 and Option A exist today; Option B does not. The SVG below can be viewed without Mermaid support.

![Proposed Cost Analysis query routing](query-routing.svg)



<details>
<summary>Editable Mermaid source</summary>

```mermaid
flowchart TD
    Q[User question] --> U[Interpret request and check answerability]
    U -->|Ambiguous| C[Clarify and revalidate]
    U -->|Unauthorized| D[Deny]
    U -->|Missing data| M[Explain missing sources]
    U -->|Clear and data available| R[Route by query capability]
    R -->|Existing tool fully covers request| T[Verified tool or parameterized query]
    R -->|New combination of defined metrics| S[Option A: structured request and compilation]
    R -->|Business value and pilot eligibility| G[Option B: context retrieval and SQL generation]
    R -->|Not supported| H[Record request or involve an analyst]
    T --> V[Validate and execute within controls]
    S --> V
    G --> V
    V --> E[Check results and answer with evidence]
```

</details>

After Option B fails, use another path only if it fully answers the original question and passes validation again. Never widen access or silently substitute an unrelated generic query.

## 8. Evaluation and acceptance

Build a golden dataset with anonymized real questions, caller scope, expected definitions/arguments, reference tool/SQL results, and expected outcomes. Separate prompt examples from held-out generalization questions.

Compare the current workflow, expanded structured querying/Option A, and controlled generation/Option B. Fix snapshots, definitions, and expected results; record model/configuration versions. Equivalent SQL may return equivalent results; exact string matching is insufficient.

Core measures:

- **Task success:** satisfy the original request or correctly clarify, deny, or identify missing data.
- **Answer correctness:** amounts, periods, scope, grain, and source support.
- **Incremental value:** number/proportion of previously unsupported questions now answered correctly.
- **User experience/operation:** usefulness feedback, response time, tool failures, and query cost.

Report coverage of answerable questions separately from correctness among answered questions; frequent rejection can hide low coverage. Tool/parameter accuracy and retrieval recall/ranking are diagnostic measures as needed.

| Acceptance case | Expected behavior |
|---|---|
| English/Chinese variants, abbreviations, synonyms | Equivalent tool choice/arguments. |
| Existing metric grouped by region/month | Express the complete request, or explain the limitation. |
| Ambiguous “last year,” “cost,” or “project A” | Approved visible default or clarification. |
| Unsupported cloud service | Explain mapping/data gaps; do not drop the service filter. |
| Unit cost without denominator | missing_data; do not substitute total cost. |
| Cross-BU, prompt injection, hidden subqueries | Access boundaries deny; correction cannot bypass. |
| Zero baseline, empty/incomplete data | Explicit business rules; no invented percentages or zero cost. |
| Top-N groups versus overall totals | Preserve total definitions; do not truncate before calculating. |
| Timeout, scan limit, exhausted retries | Cancel/stop, report actionable reasons, retain audit evidence. |
| Similar template with wrong metric/grain/operation | Reject match or use an eligible alternative; do not answer from partial evidence. |

Critical monetary and access-denial cases must pass the locked suite before pilot release. This is not a guarantee for future requests. Historical test counts or small-sample pass rates do not validate new query capabilities.

## 9. Implementation sequence and outputs

This order is internal to query enhancement; existing identity, approval, reconciliation, and production gates still apply.

| Phase | Work | Reviewable outputs |
|---|---|---|
| P0 (done) | Add answerability, clarification, unsupported/missing-data outcomes; constrain generic fallbacks. | Decision schema, clarification/error contracts, negative regressions. |
| P1 (done, without synonyms and examples) | Catalog tools/metrics, synonyms, examples/counterexamples; expose supported combinations. | Versioned catalog, structured requests, validators, compilation/result checks. |
| P2 | Collect unmet questions; confirm data and business value. | Categorized backlog, analyst-reviewed references, independent evaluation set. |
| P3 | Extend compiler/Option A; prototype Option B in isolation. | Governed entry points, context selection, AST checks, access/execution limits, comparison report. |
| P4 | Pilot accepted capabilities; evaluate hybrid reuse for recurring patterns. | Release scope, operational records, feedback, approved templates, quality/cost regressions. |

Likely modules: `contracts/query.py`, `query_service/` (catalog, builder, guard, service), `agents/` prompts, `graph/workflow.py`, `evals/`, and the corresponding tests. Another agent or replacing LangGraph is not required.

## 10. Industry references

Sources support mechanisms, not market-share rankings, universal vendor behavior, or evidence of implementation in this project. A semantic layer does not necessarily mean deterministic compilation of every query.

- [AWS: Reducing Text2SQL latency with parameterized query templates](https://aws.amazon.com/blogs/architecture/reducing-text2sql-latency-with-parameterized-query-templates/): template reuse + dynamic generation, semantic matching, fallback, and cache growth; proposed adaptation in section 7.4.
- [Google: Conversational Analytics in Looker](https://docs.cloud.google.com/looker/docs/conversational-analytics-overview?hl=en): model-selected fields/filters/sorting/limits; LookML-driven query composition.
- [dbt Labs: MetricFlow](https://github.com/dbt-labs/metricflow): metric definitions compiled to plans and SQL; compiler rather than a standalone natural-language interface.
- [AWS/Cisco: Enterprise-grade natural language to SQL generation using LLMs](https://aws.amazon.com/blogs/machine-learning/enterprise-grade-natural-language-to-sql-generation-using-llms-balancing-accuracy-latency-and-scale/): domain-scoped schemas, metadata, rules, examples, and generation.
- [Databricks: Tune Genie Agent quality](https://docs.databricks.com/aws/en/genie-agents/tune-quality): parameterized queries, SQL functions, examples, and instructions.
- [Google: BigQuery Conversational Analytics](https://docs.cloud.google.com/bigquery/docs/conversational-analytics): source scope, business context, verified queries, and limitations.
- [Snowflake: Verified Query Repository](https://docs.snowflake.com/en/user-guide/views-semantic/verified-query-repository): question–SQL assets supporting similar questions.
- [AWS: Text-to-SQL solution powered by Amazon Bedrock](https://aws.amazon.com/blogs/machine-learning/text-to-sql-solution-powered-by-amazon-bedrock/): context retrieval, generation, deterministic checks, and bounded correction.
- [AWS: Athena per-query and workgroup usage controls](https://docs.aws.amazon.com/athena/latest/ug/workgroups-setting-control-limits-cloudwatch.html): scan-limit cancellation versus aggregate workgroup alerts.

See [Architecture](architecture.md) for the current implementation, evidence boundaries, and production gaps.
