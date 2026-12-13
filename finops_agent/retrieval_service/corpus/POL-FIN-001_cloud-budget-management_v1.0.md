---
document_id: POL-FIN-001
title: Cloud Budget Management Policy
doc_type: internal_policy
version: "1.0"
effective_from: 2025-04-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: Group Finance
---
# Cloud Budget Management Policy

## 1. Purpose and scope

This policy sets out how cloud and on-premises infrastructure budgets are set, tracked and changed at Meridian Health Group. It applies to every project that carries a project code, in every institution of the Group, for AWS, Azure and on-premises hosting.

## 2. Budget ownership

Each project has one budget owner, who is the project owner named in the project register. The budget owner is accountable for staying within the approved annual budget and for explaining variances. Department managers are accountable for the sum of the project budgets in their department.

Budgets are set per financial year, which runs from 1 April to 31 March, and are split into monthly amounts. Budgets are held in the billing currency of the account: SGD accounts are budgeted in SGD and USD accounts in USD. Amounts in different currencies are never added together in budget reports.

## 3. Tracking and alerts

Budget consumption is measured on the amortized basis (effective cost) using closed billing months only. Month-to-date figures are indicative and are not used for budget decisions.

Two alert levels apply to the monthly budget of a project:

- At 80% of the monthly budget, the budget owner is notified and must confirm within 5 business days whether the forecast for the month is still within budget.
- At 100% of the monthly budget, the budget owner and the department manager are notified, and a variance note must be filed within 10 business days of the month being closed.

A one-off credit or refund that lowers the cost of a month does not count as budget headroom for later months.

## 4. Budget overruns

A forecast overrun of the annual project budget must be raised as soon as it is known. The approval needed depends on the size of the forecast overrun:

| Forecast overrun of the annual budget | Approver |
|---|---|
| Up to 10% | Department manager |
| More than 10% and up to 25% | Head of FinOps and the institution finance lead |
| More than 25% | Group CFO |

Until an overrun is approved, new resources that increase the monthly run rate of the project may not be provisioned, except to restore a clinical service.

## 5. Budget transfers

Budget may be moved between projects in the same department with the approval of the department manager. Transfers between departments or between institutions need the approval of both finance leads. Transfers are recorded in the budget register with the reason and the approver.

## 6. Review

Budgets are reviewed every quarter by Group Finance and the FinOps team. A project whose actual cost has been below 70% of budget for two consecutive quarters has its budget reduced at the next review unless the budget owner documents a planned increase.
