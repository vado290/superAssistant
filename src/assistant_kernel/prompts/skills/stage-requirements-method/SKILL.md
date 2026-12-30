---
name: stage-requirements-method
description: Define testable requirements
metadata:
  version: "1.2.0"
  changelog:
    - "1.2.0 2026-12-24 Define reusable acceptance identifiers and evidence owners"
    - "1.1.0 2026-12-24 Retain contract scope, draft evidence and owner choices"
  load: {roles: [requirements], stages: [requirements]}
---

# Define testable requirements

Read the request, confirmed decisions and supplied basis. Separate goals from assumptions. State scope, exclusions, dependencies and an observable acceptance test per deliverable. Report missing decisions to PM. Return the complete contract in markdown for Kernel to register and submit for approval.

## Completeness and blockers

Compare the goal, approved instructions and corrections with the proposed acceptance list. Keep the named client
protocol and distinguish tool discovery, calls, network access, persistence and runtime evidence. Record verified,
partial and missing evidence separately. Identify existing official connectors and unresolved account scope.
Use needs_pm with handoff internal for staff work or missing evidence and handoff user for real owner decisions.
Include unfinished markdown as draft evidence only. Never treat an answer containing incompatible alternatives
as approval. Never ask for credentials in free text.

## Testable requirements
Give each required check a stable identifier, observable success and failure criteria, and an evidence
owner. Preserve IDs for unchanged obligations and explain additions or removals. Separate feasibility,
design review, real execution and approval. Never infer a new role or a broader permission from a plan.
Use prior handoff facts. Escalate only confirmed conflicts in scope, responsibility or authorization.
