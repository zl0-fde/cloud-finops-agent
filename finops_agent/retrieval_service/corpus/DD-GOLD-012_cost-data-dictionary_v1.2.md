---
document_id: DD-GOLD-012
title: Cost Reporting Data Dictionary
doc_type: data_dictionary
version: "1.2"
effective_from: 2025-01-01
effective_to:
business_units: [ALL]
cloud_provider: ALL
access_roles: []
owner: Data Platform Team
---
# Cost Reporting Data Dictionary

## 1. About this dictionary

This dictionary describes the fields of the cost reporting tables that analysts and assistants query. Field names follow the FinOps Open Cost and Usage Specification (FOCUS) where an equivalent exists. One row of the cost table is one charge for one resource, one day and one charge category.

## 2. Cost and usage fields

| Field | Unit | Meaning | Notes |
|---|---|---|---|
| billed_cost | Billing currency | The amount invoiced for the charge | Invoice basis. Upfront commitment fees appear in the month they are paid |
| effective_cost | Billing currency | The amortized cost of the charge after commitment discounts | Amortized basis. Upfront fees are spread over the commitment term |
| list_cost | Billing currency | The cost of the usage at the public on-demand price | Used to measure discounts, not to report spend |
| usage_quantity | Usage unit of the service | The amount of the service consumed | Hours, gigabyte-months or requests, depending on the service |
| currency | ISO code | The billing currency of the account | SGD or USD. Amounts in different currencies are never added |

Footnote: cost fields are stored as decimal numbers with two decimal places. Rounding is applied once, to the final total, not to each row.

## 3. Charge categories

| charge_category | Meaning | Counted as usage |
|---|---|---|
| Usage | Charges for consumed resources | Yes |
| Purchase | Upfront and recurring commitment fees | No |
| Tax | Taxes on the invoice | No |
| Credit | Amounts deducted by the provider | No |
| Adjustment | Corrections and refunds for earlier periods | No |

Credits and adjustments carry original_billing_period, the month of the usage they relate to, which can be earlier than the month they are booked in.

## 4. Dimensions

| Field | Meaning | Example |
|---|---|---|
| billing_period | Calendar month of the charge in the UTC+8 business time zone | 2026-05 |
| provider | Source of the charge | AWS, AZURE or ONPREM |
| account_id | Provider account or subscription | Twelve-digit account number |
| service | Provider service name | Amazon EC2 |
| project_id | Project code from the project register | PRJ-0101 |
| department_code | Institution and department | RGH-CLIN |
| environment | Deployment environment | prod, staging or dev |
| criticality | Criticality from the resource register | normal, high or critical |

## 5. Closed months

The table of published periods lists, for each provider, the months that are closed and when they were published. Queries for reports read closed months only. The latest closed month can differ by provider: on-premises months close earlier than cloud months.

## 6. Month-over-month change components

A month-over-month change is split into four components that always add up to the total change: usage change, rate change (price and discount), credit and adjustment change, and other charges. The split is calculated by the query service, not by the reader of the figures.
