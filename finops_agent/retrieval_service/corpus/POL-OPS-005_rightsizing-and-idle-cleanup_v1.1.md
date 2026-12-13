---
document_id: POL-OPS-005
title: Rightsizing and Idle Resource Cleanup Guideline
doc_type: internal_policy
version: "1.1"
effective_from: 2025-09-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: FinOps Team
---
# Rightsizing and Idle Resource Cleanup Guideline

## 1. Purpose

This guideline describes how rightsizing and cleanup candidates are found, checked and handed over for a decision. It does not replace the Production Change Management Standard (POL-OPS-004), which decides whether and when a production resource may be changed.

## 2. Where candidates come from

Candidates are taken from the recommendations of the providers: AWS Cost Optimization Hub and Azure Advisor. The FinOps team does not compute its own utilization figures. A recommendation is evidence for a review, not an instruction.

A cost increase alone is not a reason to downsize. A proposal to reduce capacity must cite the utilization evidence in the vendor recommendation, measured over at least 30 days, and must be checked against the business requirements of the service.

## 3. Checks before a candidate is proposed

Each candidate is checked in this order:

1. Can it be changed? Look up the environment and criticality of the resource. Critical production resources are excluded from routine rightsizing and follow POL-OPS-004 section 3.
2. Does it really save money? Estimate the saving on the amortized basis (effective cost), after deducting the share of the resource that is already covered by a Savings Plan or Reserved Instance. A resource fully covered by a commitment saves nothing when it is downsized until the commitment ends.
3. Is the project still running? A project that ends within 3 months is not rightsized unless the saving before the end date is larger than the effort of the change.
4. Is there budget pressure? Candidates in projects that are over budget are listed first.

## 4. Rightsizing

A rightsizing proposal names the resource, the current and the proposed configuration, the 95th-percentile utilization from the vendor recommendation, the estimated monthly net saving with its assumptions, the approver required and the rollback method. Downsizing by more than one instance size in a single step is not proposed for production resources.

## 5. Idle resources

A resource counts as idle when the provider reports it as unused for at least 30 days, for example an unattached volume or a load balancer without targets.

- An unattached volume is deleted only after a snapshot has been taken. The snapshot is kept for 30 days and then deleted unless the project owner asks to keep it.
- Idle resources in dev and staging may be removed with the approval of the project owner.
- Idle resources in production follow the change class of the resource in POL-OPS-004.

## 6. Reporting savings

Savings are estimated before the change and measured after it. The measured saving is the difference between the first full closed billing month after the change and the last full closed billing month before it, on the amortized basis. Credits and refunds are excluded from measured savings.
