---
document_id: SOP-RGH-010
title: Riverside General Hospital Clinical Systems Change Window Supplement
doc_type: sop
version: "1.0"
effective_from: 2025-08-01
effective_to:
business_units: [RGH]
cloud_provider: ALL
access_roles: []
owner: RGH Clinical Systems
---
# Riverside General Hospital Clinical Systems Change Window Supplement

## 1. Scope

This supplement applies to production systems owned by the Clinical Systems department of Riverside General Hospital (department code RGH-CLIN). It narrows the Group change window in POL-OPS-004 for these systems.

## 2. Change window for RGH clinical systems

Changes to RGH clinical production systems are made only on Sunday between 01:00 and 04:00, business time (UTC+8). The Saturday evening part of the Group window is not used, because the emergency department is busiest then.

The radiology image archive has a further restriction: storage changes are not made in the last 5 calendar days of a month, when month-end reporting reads the archive heavily.

## 3. Sign-off

The service owner for RGH clinical systems is the Head of Clinical Systems at Riverside General Hospital. The clinical lead for a change is the head of the clinical department that uses the system. Both must sign off a major change at least 5 business days before the window.

## 4. Contact during the window

The duty clinical systems engineer must be on site for the whole window and confirms with the ward duty managers before and after the change.
