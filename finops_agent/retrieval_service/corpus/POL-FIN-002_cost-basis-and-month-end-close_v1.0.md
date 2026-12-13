---
document_id: POL-FIN-002
title: Cost Reporting Basis and Month-End Close Standard
doc_type: internal_policy
version: "1.0"
effective_from: 2025-01-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: Group Finance
---
# Cost Reporting Basis and Month-End Close Standard

## 1. Purpose

Cost figures are quoted on more than one basis. This standard defines each basis, says which one is the default for which reader, and defines when a billing month counts as closed.

## 2. Cost bases

Three cost bases are reported:

- Invoice basis (billed cost): what the provider invoiced in the month. Upfront payments for Savings Plans and Reserved Instances appear in the month they were paid.
- Amortized basis (effective cost): the invoice cost with upfront commitment payments spread over the months of the commitment term, and with commitment discounts applied to the resources that used them.
- List price (list cost): what the usage would have cost at the public on-demand price, before any discount. It is used only to measure discount rates.

Every cost figure in a report, a ticket or an answer must state its basis and its billing period.

## 3. Default basis by reader

When a reader does not name a basis, the default depends on their role:

- Finance analysts receive the invoice basis, because their work is reconciliation against invoices and payments.
- Project owners, department managers and cloud engineers receive the amortized basis, because it reflects what the project consumed in the month.

If the invoice basis and the amortized basis for the same scope and period differ by more than 10% of the larger figure, both figures must be shown together with the charge categories that explain the gap.

## 4. Month-end close calendar

A billing month is closed when the provider has issued its final invoice data and the reconciliation checks have passed.

- AWS and Azure months close on the 20th day of the following month.
- On-premises months close on the last day of the month itself, when the internal recharge run is complete.

Closed months are published to the reporting tables within 2 business days of the close date. Reports and automated answers use closed months only. If a reader asks for a month that is not closed yet, the answer must say so and give the expected close date; another month must not be substituted without the reader agreeing.

## 5. Late changes to a closed month

Charges that arrive after a month is closed are booked in the month in which they arrive and carry the original billing period they belong to. A closed month is not reopened. Credits, refunds and other adjustments are handled under POL-FIN-006.

## 6. Time zone and periods

Billing periods are calendar months in the UTC+8 business time zone. A period includes its first day and excludes the first day of the next period.
