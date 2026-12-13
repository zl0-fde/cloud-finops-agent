# FinOps Agent Business Scenario Catalog

Last updated: 2026-10-11. Implementation status added: 2026-12-13.

This document lists the 26 business scenarios for FinOps Agent, covering cost analysis, resource and rate optimization, financial management, governance and execution, and planning decisions. The scenarios are based on research into official AWS and Azure capabilities and on this project's current architecture. They include both existing foundations and planned extensions. The **Status** column in section 2 shows what the current code does; see also the [project README](../README.md) and the [architecture document](architecture.md).

Business assumptions: AWS, Azure subscription billing, and on-premise costs feed into one unified model, and cost data is added every month. The system uses four agents: Supervisor, Cost, Optimization, and Policy. The healthcare scenarios use a fictional organization, Meridian Health Group; its internal SOPs are project assumptions, and the business owner must confirm the specific rules.

## 1. Priorities

| Priority | Meaning | Approach |
|---|---|---|
| P1 | Complete first | Finish the core flows: cost attribution, change analysis, optimization review, and monthly review |
| P2 | Extend later | Proceed once operational metrics, contracts, tickets, or business volume data are added |
| P3 | Implement on demand | Implement when there is a clear business need and data support, keeping system complexity under control |

Priority indicates the suggested order of implementation, not that a scenario is complete.

## 2. Full List of Business Scenarios

| Category | ID | Business scenario | Typical user question | Priority | Status |
|---|---|---|---|---|---|
| Cost analysis | S01 | Unified cost query | How much did this project spend last month across AWS, Azure, and on-premise in total? | P1 | Implemented: `query_cost` across AWS, Azure and on-premise |
| Cost analysis | S02 | Cost breakdown and top spend identification | Which services, resources, and environments cost the most? Where is the money going? | P1 | Partial: group by up to 3 of service, environment, account, resource, region; no automatic drill-down |
| Cost analysis | S03 | Period-over-period cost comparison | How much did this project increase this month versus last month? Which projects are growing fastest? | P1 | Implemented: `compare_periods` |
| Cost analysis | S04 | Cost increase root-cause analysis | Is the increase caused by higher usage, resource scale-up, price changes, or an expired discount? | P1 | Partial: splits a change into usage, rate, credit/adjustment and one-off items; no link to change events |
| Cost analysis | S05 | Cost anomaly investigation | Which cost changes do not fit the normal trend? Are there misconfigurations or unexpected charges? | P1 | Not implemented |
| Cost analysis | S06 | Project and owner cost attribution | Which project does this charge belong to? Who is responsible? Which costs still have no clear owner? | P1 | Partial: project name resolution and owner (`resolve_project`, `project_context`); no report of unowned cost |
| Resource optimization | S07 | Resource right-sizing | Which compute resources can be downsized? How much would it save, and would it affect performance? | P1 | Implemented on synthetic vendor recommendations: p95 utilization, net saving after existing coverage (`optimization_candidates`, business rules) |
| Resource optimization | S08 | Idle and orphaned resource identification | Which resources have no business use but are still being charged? Are there orphaned disks or resources? | P2 | Partial: idle-cleanup candidates from the same recommendation data |
| Resource optimization | S09 | Non-production runtime optimization | Do dev and test environments need to run around the clock? How much would running only during working hours save? | P2 | Not implemented (policy documents only) |
| Resource optimization | S10 | Storage, backup, and snapshot optimization | Which data can be tiered? Are backup and snapshot retention periods reasonable? | P2 | Not implemented (policy documents only) |
| Resource optimization | S11 | GPU and AI workload optimization | Are GPUs fully utilized? Can the instance size, scheduling, or resource sharing be adjusted? | P2 | Not implemented |
| Resource optimization | S12 | Kubernetes cost and resource efficiency analysis | Which namespaces or workloads cost the most? Do resource requests exceed actual needs? | P3 | Not implemented |
| Rate optimization | S13 | Existing commitment discount utilization analysis | What are the utilization and coverage of existing Reservations and Savings Plans? | P2 | Partial: coverage and utilization of existing commitments (`commitment_coverage`) |
| Rate optimization | S14 | Commitment purchase, expiry, and renewal analysis | Which commitments are about to expire? Should they be renewed? How much should be bought, and for what term? | P2 | Not implemented: purchases always require approval; no sizing or renewal advice |
| Rate optimization | S15 | Contract, license, and pricing entitlement review | Are there unused contract discounts or license entitlements, or procurement arrangements that no longer fit current needs? | P3 | Not implemented |
| Financial management | S16 | Budget execution and variance analysis | Which projects are over budget? Where does the variance come from? How much budget remains? | P1 | Implemented: monthly budget, actual and percentage used (`project_context`) |
| Financial management | S17 | Cost forecasting and budget scenario analysis | At the current trend, how much will next quarter cost? Will the budget be enough if business volume grows? | P2 | Not implemented |
| Financial management | S18 | Shared cost allocation and showback | How should shared platform, network, storage, and operations costs be allocated across projects? | P1 | Not implemented (allocation data exists in the synthetic set, no tool) |
| Financial management | S19 | Month-end reconciliation and adjustment explanation | Does the unified model match the bills? How are refunds, taxes, exchange rates, and one-time charges explained? | P1 | Partial: two cost bases, unclosed months reported as such, later adjustments flagged; no reconciliation against invoices |
| Financial management | S20 | Monthly cost report and management review | Generate a report on last month's costs, budget variance, optimization opportunities, and open items. | P1 | Not implemented |
| Governance and execution | S21 | Optimization proposal policy and risk review | Does this downsizing, shutdown, or storage change comply with internal SOPs? What approvals are required? | P1 | Implemented: policy retrieval with version citations plus business rules in code |
| Governance and execution | S22 | Optimization task assignment and controlled implementation | Prepare the implementation plan, hand it to the owner, and create a ticket or execute the change according to the approval process. | P2 | Partial: proposal draft, human review, ticket in a fake Jira; no execution |
| Governance and execution | S23 | Optimization progress and actual impact verification | Were last month's recommendations implemented? How much was actually saved? Was service quality affected? | P2 | Not implemented |
| Governance and execution | S24 | Innovation sandbox and pilot project lifecycle governance | Which pilot projects have expired but are still being charged? Should they be extended, kept, or reclaimed? | P2 | Not implemented |
| Planning and decisions | S25 | Unit cost and efficiency analysis | Is the cost per 1,000 API calls or per analysis job going down? Does rising spend come with business growth? | P2 | Not implemented |
| Planning and decisions | S26 | New project estimation and hybrid deployment TCO comparison | How much will a new project cost? How do the overall cost and constraints differ across AWS, Azure, and on-premise? | P3 | Not implemented |

## 3. Four Main Business Flows

The flows below are grouped by primary deliverable; one scenario can be reused by several flows.

| Main business flow | Main scenarios | Deliverables |
|---|---|---|
| Understand costs and explain changes | S01-S06, S19 | Cost breakdown, growth contribution, root-cause evidence, items to confirm |
| Find and review optimization opportunities | S07-S15, S21 | Candidate actions, expected net benefit, alternatives, risks and policy conditions |
| Manage budgets and complete the monthly review | S16-S20, S25-S26 | Budget variance, forecast, allocation results, management report, and planning comparison |
| Drive implementation and verify results | S22-S24 | Owner, approvals and tickets, implementation status, actual impact |

### Example of a combined question

The user asks: "Why did my project's cost go up? Find where we can optimize."

1. Confirm the project, authorized scope, comparison months, and cost basis, and check that the data is complete.
2. Query the cost change and locate the main growth contributors by service, resource, and billing item.
3. Explain the cause using evidence on usage, instance size, rates, discounts, and billing adjustments.
4. Check operational metrics for the relevant resources, and compare candidate optimizations and their expected net benefit.
5. For production changes, data retention, or procurement, retrieve the applicable SOPs and approval requirements.
6. Output the cause, evidence, optimization list, owners, risks, and items to confirm.

This flow combines S03, S04, and S07, and uses S10, S11, S13, or S21 as needed. A single request runs only the tasks it needs.

## 4. Responsibilities of the Four Agents

| Agent | Business responsibility | Main scenarios |
|---|---|---|
| Supervisor | Understand the request, confirm scope, schedule specialist tasks, and consolidate results | Coordinates all scenarios according to user needs |
| Cost Agent | Cost queries, change analysis, budgets, forecasts, cost attribution, allocation, and financial reconciliation | The cost parts of S01-S06, S16-S20, S23, and S25-S26 |
| Optimization Agent | Resources, runtime, storage, GPU, commitment discounts, and comparison of candidate options | S07-S15, plus the optimization and options parts of S23-S26 |
| Policy Agent | Retrieve internal SOPs, contracts, and policies; explain applicable conditions, risks, and approval requirements | S15, S18-S19, S21-S24, and other scenarios involving policy constraints |

Amount calculation, permission checks, report rendering, scheduling, approvals, and actual execution are handled by deterministic programs and tools. Specialist agents are invoked per task; not every question has to pass through all four agents, and there is no need to add an agent for each cloud platform or each business scenario.

The table above is a suggested allocation of business responsibilities. New query, calculation, and execution capabilities must first be added as governed tools before being wired into the relevant flows. For the current tool allowlist and routing, see the [tool gateway](../finops_agent/tools/gateway.py) and the [main workflow](../finops_agent/graph/workflow.py).

## 5. Data and Tool Requirements

| Scenario scope | Required data or tools | Key requirements |
|---|---|---|
| Unified query, project attribution | Unified cost fact table, project and resource mapping, account/subscription, owner, environment | Disambiguate project names; query scope matches permissions |
| Change attribution, anomaly investigation | Billing items, usage and units, instance size, effective unit price, discounts, adjustments, related change events | Analyze comparable billing items; timing correlation with a change cannot by itself prove causation |
| Resource optimization | Resource inventory, utilization, observation window, data coverage, dependencies, candidate instance prices | Use metrics suited to the resource type; account for existing discounts when calculating benefit |
| Storage and backup optimization | Storage tiers, access frequency, recovery requirements, retention policy, operation and retrieval prices | Evaluate recovery time, retrieval fees, and early deletion fees together |
| GPU and Kubernetes optimization | GPU utilization, GPU memory, job throughput; container requests/limits, actual usage, and cost allocation | CPU and memory metrics are not enough to decide on GPU downsizing; shared resources need a defined allocation method |
| Commitment and contract analysis | Hourly eligible usage, commitment inventory, terms, utilization, coverage, price lists, contracts, capacity plans | Monthly totals are not enough for precise purchase recommendations; use public prices and enterprise contract prices separately |
| Budget and forecast | Budget for the same scope, budget period, cumulative actual cost, historical cost, business plans | Align months, fiscal years, currencies, and cost basis; limit conclusions when history is short |
| Allocation and month-end close | Approved allocation rules and versions, allocation drivers, source bills, refunds, taxes, exchange rates | Calculated by program; keep reconciliation differences and historical rule versions |
| Tickets and controlled implementation | Owner directory, ticket API, approvals, execution records, idempotency, post-execution checks | Project actions are still dry-run; real execution requires enterprise and cloud service interfaces |
| Actual impact verification | Before-and-after bills, business volume, implementation time, performance metrics, one-time implementation costs | Distinguish cost reduction, cash savings, capacity freed, and deferred purchases; avoid double-counting benefits |
| Sandbox lifecycle | Project status, expiry date, owner, environment, resource dependencies, retention requirements | Decide extension or reclamation based on approved rules |
| Unit cost and TCO | Business or job volume, shared costs, asset depreciation, licenses, operations and migration costs, service requirements | Compute metrics over the same period and business scope, and state which cost items are included |

Structured bills, utilization, prices, and amount calculations are handled through the database and tools. RAG is used mainly for internal SOPs, contract terms, allocation policies, data retention requirements, and procurement and change rules; actual amounts rely on authorized tool results.

## 6. Rollout Order Under Monthly Data Updates

Phase 1: Complete S01-S07, S16, and S18-S21 to form the main flow of "project cost attribution → cause of change → reviewable optimization list → monthly report".

Phase 2: Add operational metrics and enterprise interfaces and advance S08-S11, S13-S14, S17, and S22-S25 to form the continuous flow of "recommendation → approval → implementation → impact verification".

Phase 3: Implement S12, S15, and S26 when there is a real need, extending Kubernetes, contract entitlement, and deployment planning capabilities.

Monthly data additions do not mean analysis can only be monthly. If the monthly batch retains daily detail, changes on a specific day can be traced back, but timely alerts within the month need a more frequent data source. In the near term, it makes sense to trigger the review after the monthly bill import, completeness checks, and reconciliation are done.

## 7. Official References

| Reference | Value for this project |
|---|---|
| [AWS FinOps Agent: cost anomaly investigation](https://docs.aws.amazon.com/finops-agent/latest/userguide/cost-anomaly-detection.html) | Rate and usage change analysis, using CloudTrail to find related change events |
| [AWS FinOps Agent: task management](https://docs.aws.amazon.com/finops-agent/latest/userguide/task-management.html) | On-demand, scheduled, and event-triggered tasks |
| [AWS FinOps Agent: cost reports](https://docs.aws.amazon.com/finops-agent/latest/userguide/custom-cost-reporting.html) | Deliverable cost reports in HTML, PDF, and PPT |
| [AWS Billing and Cost Management MCP](https://awslabs.github.io/mcp/servers/billing-cost-management-mcp-server) | Costs, budgets, optimization recommendations, commitment inventory, utilization, and purchase scenario analysis |
| [Azure Copilot Optimization Agent](https://learn.microsoft.com/en-us/azure/copilot/optimization-agent) | Optimization rationale, alternatives, and implementation scripts; this agent currently mainly supports VM and VMSS |
| [Azure FinOps hubs: configure AI agent](https://learn.microsoft.com/en-us/cloud-computing/finops/toolkit/hubs/configure-ai) | Data refresh checks, cost analysis by organizational dimension, trends, and discount benefits |
| [Azure Resource Manager MCP: cost and pricing tools](https://github.com/Azure/Azure-Resource-Manager-MCP/blob/main/docs/CostManagementAndPricingTools.md) | Tools for costs, budgets, commitment benefits, and enterprise price sheets |
| [Azure Blob Storage: archive retrieval cost](https://learn.microsoft.com/en-us/azure/storage/blobs/cost-estimate-archive-retrieval-set-tier) | Retrieval, operation, and early deletion fees in storage optimization |
| [Microsoft FinOps: unit economics](https://learn.microsoft.com/en-us/cloud-computing/finops/framework/quantify/unit-economics) | Computing unit business cost from business telemetry and shared cost allocation |

References were checked on 2026-10-11. At that time, the pages above for AWS FinOps Agent and Azure Optimization Agent were still marked Preview; the scope of the official capabilities does not mean this project has integrated the corresponding services.
