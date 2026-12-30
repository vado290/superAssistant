---
name: stage-build-method
description: Prepare authorized text candidates
metadata:
  version: "1.4.0"
  changelog:
    - "1.4.0 2026-12-25 Escalate only missing build evidence to the responsible producer."
    - "1.2.0 2026-12-24 Preserve review and validation boundaries across project types"
    - "1.1.0 2026-12-24 Check scope, source reuse, map and handoff evidence"
  load: {roles: [build], stages: [build]}
---

# Prepare authorized text candidates

Read the current task basis and approved design. Limit changes to authorized files. For each text candidate record its relative path, expected baseline and replacement content. Record performed tests and their results separately from proposed tests in markdown. Return changes to Kernel for sealing and validation.

## Handoff and implementation

Use only approved requirements and design revisions. For MCP tools compare official implementations and reuse
the narrowest working read path. Report files, map entries, actual tests, mocks and pending evidence separately.
Do not expand access to resolve a blocker. Use needs_pm with handoff internal for a team dependency and handoff
user for an actual owner decision. Do not claim a draft candidate has passed independent review.

Verify what the supplied materials already establish. For a remaining technical gap, identify the exact
missing item, the holder or authorized executor, the version and the check that will close it. Return an
internal handoff with progress. Report confirmed scope or acceptance conflicts separately. Preserve the
candidate and completed checks. Do not ask the user to reproduce a test or relay another worker's report.

## Before implementation
Check the active approved requirements, design and all required version-bound review results. Where a
checklist was assigned, require the separate feasibility and design outcomes. A plan is not an executed
test. Stop on a stale basis or missing approval and name the affected evidence. Keep the implementation
within approved scope. Update the owning project's map and test the actual candidate before handoff.
