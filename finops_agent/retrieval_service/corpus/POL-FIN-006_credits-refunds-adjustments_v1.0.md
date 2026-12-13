---
document_id: POL-FIN-006
title: Credits, Refunds and Billing Adjustments Handling
doc_type: internal_policy
version: "1.0"
effective_from: 2025-03-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: Group Finance
---
# Credits, Refunds and Billing Adjustments Handling

## 1. Purpose

Providers issue credits, refunds and adjustments after the usage they relate to. This document says how they are booked and how they must be described, so that a credit is not mistaken for a drop in usage.

## 2. Definitions

- A credit is an amount the provider deducts from an invoice, for example a service-level credit after an outage or a promotional credit.
- A refund is money returned for a charge that was invoiced in error.
- An adjustment is any other correction to an earlier invoice.

All three are recorded with their own charge category and are kept separate from usage charges.

## 3. Booking

A credit, refund or adjustment is booked in the billing month in which the provider issues it. The record also carries the original billing period: the month of the usage it relates to. Closed months are not reopened to move a credit back to its original month.

The amount is attributed to the project and account that incurred the original charge. A credit that cannot be attributed to a project is attributed to the shared cost pool and allocated under POL-FIN-007.

## 4. Analysis and reporting

Credits, refunds and adjustments are one-off items. They are reported on their own line in every explanation of a month-over-month change.

- A cost decrease caused by a credit must be described as a one-off credit, with the original billing period it relates to. It must not be described as a decrease in usage.
- When credits and adjustments make up 30% or more of a month-over-month change, the explanation must state this first, before any other driver.
- A credit is not a saving. It is not counted towards savings targets and cannot be used as evidence that an optimization worked on one project or could be repeated on another.

## 5. Forecasts and budgets

Forecasts are based on usage charges. One-off credits are removed from the history before a trend is calculated. A credit received in one month does not create budget headroom for later months.

## 6. Disputes

A project owner who believes a charge was invoiced in error raises a billing dispute with the FinOps team within 60 days of the invoice date. The FinOps team files the claim with the provider and records the outcome.
