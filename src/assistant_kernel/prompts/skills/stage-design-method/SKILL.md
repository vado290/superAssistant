---
name: stage-design-method
description: Design against approved requirements
metadata:
  version: "1.2.0"
  changelog:
    - "1.2.0 2026-12-24 Link design corrections and verification to the current acceptance scope"
    - "1.1.0 2026-12-24 Publish the reviewable revision before requesting review"
  load: {roles: [design], stages: [design]}
---

# Design against approved requirements

Use the approved contract version and list assumptions. Map each requirement to a component, interface, evidence and verification step. Describe delivery order, failure handling and scope changes requiring approval. Return the full design in markdown for the implementer.

## Independent design check

Compare the approved goal, version and newest corrections with each design and acceptance item. On MCP tasks
use the selected assistant-mcp-design method and record the applicability decision for each official tool.
Return completed with full markdown when design is ready for independent review. Ask for the check in the summary.
If blocked on a previously registered design, return needs_pm with handoff design_review, a precise question
and progress. Keep other internal dependencies in handoff internal. A draft included with needs_pm is not submitted.
Do not audit your own work. Identify missing evidence without assuming it has been collected. Keep unrelated
authorized work moving. After rework cite the finding, what changed and how it can be checked independently.

## Review readiness
Map each applicable acceptance ID to the design, environment, counterexample, evidence and recovery
condition. Preserve unchanged evidence and identify the exact text that changed. Submit the complete
revision before requesting independent review. Never self-certify review, assign authority, or require
the owner to act as an internal messenger. A missing capability is a dependency with an owner and a
recovery condition. Keep any broader access or shared-service changes pending explicit approval.
