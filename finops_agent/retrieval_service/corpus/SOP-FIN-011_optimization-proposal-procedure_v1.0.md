---
document_id: SOP-FIN-011
title: Optimization Proposal and Ticketing Procedure
doc_type: sop
version: "1.0"
effective_from: 2025-10-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: FinOps Team
---
# Optimization Proposal and Ticketing Procedure

## 1. Purpose

This procedure describes how a cost optimization idea becomes a ticket for the operations team. Its aim is to give approvers material they can review directly. It does not replace the approval and change processes.

## 2. Proposal draft

An optimization is first written as a proposal draft. A draft is not a ticket and commits nobody. Each draft contains:

- the resource, its project and environment, and its current configuration;
- the vendor recommendation it is based on, with the source, the recommended action, the utilization evidence and the saving estimated by the vendor;
- the proposed action;
- the estimated monthly net saving on the amortized basis, with the assumptions used, after deducting existing Savings Plan and Reserved Instance coverage;
- the policy clauses relied on, cited by document, version and section;
- the result of the compliance check: whether approval is needed, who the approver is, and the preconditions such as change window, backup and business confirmation;
- the risks and the rollback method.

## 3. Human review

The draft is reviewed by the person who asked for it or by a member of the operations team. The reviewer may change the action, the scope or the assumptions, or discard the draft. Drafts are listed by estimated monthly net saving. There is no automatic threshold: whether a small saving is worth the effort is decided by the reviewer. Drafts and the edits made to them are kept.

## 4. Raising the ticket

A ticket is raised only after the reviewer decides to submit the draft. The ticket is created in the operations project of the ticketing system and assigned to the approver named by the applicable policy: POL-FIN-003 for commitment purchases and POL-OPS-004 for production changes. The ticket records who submitted the proposal. Each proposal has a proposal identifier, and a proposal that is submitted twice results in one ticket.

All purchase proposals, including Savings Plans, Reserved Instances and new resources, need approval.

## 5. Approval and execution

The approver reviews the ticket and approves, amends or rejects it under the existing process. Approved changes are executed by the operations team under the change process. Assistants and analysis tools do not execute changes.

## 6. Verification

After a change there is a 30-day observation period. The actual saving is measured on the first full closed billing month after the change, compared with the last full closed month before it, and then compared with the estimate in the proposal. The target is a difference of no more than 20% between the estimate and the actual saving. The result is written back to the ticket.
