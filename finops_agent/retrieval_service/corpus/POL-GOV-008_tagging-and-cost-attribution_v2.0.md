---
document_id: POL-GOV-008
title: Tagging and Cost Attribution Standard
doc_type: internal_policy
version: "2.0"
effective_from: 2025-07-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: FinOps Team
---
# Tagging and Cost Attribution Standard

## 1. Purpose

Cost can be attributed to a project only when resources carry the right tags. This standard lists the mandatory tags and the follow-up for untagged cost.

## 2. Mandatory tags

Every resource that can be tagged carries these tags from the moment it is created:

| Tag key | Meaning | Example |
|---|---|---|
| project-id | Project code from the project register | PRJ-0101 |
| department | Department code | RGH-CLIN |
| environment | prod, staging or dev | prod |
| criticality | normal, high or critical | critical |
| owner | Mailbox of the owning team | team mailbox |

Tag keys are lower case. The values of project-id and department must match the registers exactly; free text is rejected by the provisioning pipeline.

## 3. Untagged and mistagged cost

Cost without a valid project-id is reported as unattributed and is placed in the shared cost pool until it is corrected. The FinOps team reports unattributed cost per account every closed month.

If the unattributed cost of an account is more than 5% of the cost of that account in a closed month, the account owner must correct the tags within 15 business days. If it is still above 5% in the next closed month, the matter is escalated to the department manager.

## 4. Corrections

A corrected tag applies from the date of the correction. Closed months are not restated. If a correction moves cost between departments, the finance leads of both departments are informed.

## 5. Shared resources

A resource used by several projects is tagged with the project that owns it, and its cost is shared through the allocation method in POL-FIN-007, not by splitting tags.
