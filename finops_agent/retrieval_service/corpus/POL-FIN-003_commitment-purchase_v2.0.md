---
document_id: POL-FIN-003
title: Commitment Purchase Policy
doc_type: internal_policy
version: "2.0"
effective_from: 2026-01-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: Group Finance
---
# Commitment Purchase Policy

## 1. Purpose and scope

This policy governs the purchase of discounted commitments from cloud providers: AWS Savings Plans, AWS Reserved Instances, Azure savings plans and Azure reservations. Version 2.0 replaces version 1.0 from 1 January 2026. It raises the approval thresholds and adds rules for projects that end during the commitment term.

## 2. Principles

Commitments lower the unit price in exchange for a promise to pay for a fixed amount of usage over a term. A commitment that is not used is a loss. Commitments are therefore bought centrally by the FinOps team for the Group, not by individual projects. A vendor recommendation to buy a commitment is a starting point for analysis and is never bought automatically.

## 3. Approval

Every commitment purchase needs approval before it is made, whatever its size. There is no amount below which a purchase can go ahead without approval. The approver depends on the total commitment over the full term, converted to SGD:

| Total commitment over the term | Approver |
|---|---|
| Up to SGD 100,000 | Head of FinOps |
| More than SGD 100,000 and up to SGD 500,000 | Group CFO |
| More than SGD 500,000 | Finance Committee |

The request for approval must state the commitment type, term, payment option, hourly commitment, the usage baseline it is sized on, the forecast utilization over the term and the estimated net saving on the amortized basis.

## 4. Term and payment option

One-year terms are preferred. Three-year terms need the approval of the Group CFO whatever the amount. The no-upfront payment option is the default; partial or all-upfront payment needs a written comparison of the extra discount with the cost of paying early.

## 5. Usage baseline

The commitment is sized on the steady usage baseline, which is the lowest hourly usage sustained over the previous 3 closed billing months, not the average. The following usage is excluded from the baseline:

- usage of a project whose planned end date falls before the end of the commitment term;
- usage of temporary workloads such as migrations, data backfills, load tests and proof-of-concept environments;
- usage that is already covered by an existing Savings Plan, Reserved Instance or reservation.

If a project ends within the term, its usage does not justify a commitment, even when the provider recommends one. The recommendation is recorded as not applicable with the project end date as the reason.

## 6. Coverage and utilization targets

Total coverage of the steady usage baseline by commitments must not exceed 80%. The forecast utilization of a new commitment over its whole term must be at least 90%. The forecast must be shown month by month in the request so that the approver can see when utilization would fall.

## 7. After the purchase

Commitment utilization and coverage are reviewed monthly by the FinOps team. A commitment whose utilization falls below 85% for two consecutive closed months is reported to the Head of FinOps with a plan to restore it. Savings from commitments are reported on the amortized basis.
