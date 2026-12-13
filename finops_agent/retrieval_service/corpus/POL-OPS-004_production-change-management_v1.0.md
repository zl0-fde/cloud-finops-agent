---
document_id: POL-OPS-004
title: Production Change Management Standard
doc_type: internal_policy
version: "1.0"
effective_from: 2025-06-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: Group Technology Operations
---
# Production Change Management Standard

## 1. Purpose and scope

This standard applies to every change to a resource in a production environment, including changes proposed to reduce cost such as rightsizing, changing a storage class, stopping or deleting a resource. Non-production environments (dev and staging) are covered by section 6.

## 2. Change classes

Each resource has a criticality in the resource register: normal, high or critical. Critical resources are those whose failure stops a clinical service or patient-facing system, for example the primary database of an emergency triage system.

| Environment and criticality | Change class | Approval |
|---|---|---|
| Production, normal | Standard change | Service owner |
| Production, high | Normal change | Service owner and Change Advisory Board |
| Production, critical | Major change | Service owner, clinical lead of the service and Change Advisory Board |

## 3. Rules for critical resources

Low utilization does not by itself justify changing a critical resource. A critical resource is sized for peak clinical demand and for failover, so average or 95th-percentile utilization can be low by design.

A cost-driven change to a critical resource, including a vendor rightsizing recommendation, may go ahead only when all of the following are met:

- the service owner and the clinical lead of the service have confirmed in writing that the reduced capacity meets peak demand and failover requirements;
- the Change Advisory Board has approved the change as a major change;
- a tested backup exists that is less than 24 hours old;
- a rollback plan has been written and the rollback can be completed inside the change window;
- the change is made in an approved change window.

Until these conditions are met, the recommendation is recorded as blocked and is not presented as an available saving.

## 4. Change windows

Changes to production resources are made in the weekly change window: Saturday 22:00 to Sunday 04:00, business time (UTC+8). Critical resources have one additional constraint: only one critical resource of a service may be changed in a single window.

No production changes are made during a change freeze. Change freezes run from 15 December to 5 January and during any period declared by the Group Chief Information Officer, for example a public health emergency. Institutions may publish supplementary windows for their own systems; a supplement can narrow these windows but cannot widen them.

## 5. After the change

Each cost-driven production change is followed by a 30-day observation period. During this period performance alerts for the changed resource are reviewed weekly. If the service owner reports a performance impact, the change is rolled back and the saving is not claimed.

## 6. Non-production environments

Changes to dev and staging resources need the approval of the project owner only and may be made on any business day. Non-production resources may be stopped outside working hours without a change request.

## 7. Who executes changes

Changes are executed by the cloud operations team through the existing change process. Analysis tools and assistants may prepare evidence and draft proposals; they do not execute changes and hold no write access to cloud resources.
