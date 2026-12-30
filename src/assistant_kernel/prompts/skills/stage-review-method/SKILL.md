---
name: stage-review-method
description: Review the locked candidate
metadata:
  version: "1.4.0"
  changelog:
    - "1.4.0 2026-12-25 Check evidence at the right stage and distinguish scripted routing from observed behavior."
    - "1.3.0 2026-12-25 Judge executability, not evidence already collected; Kernel owns the isolation proof"
    - "1.2.0 2026-12-24 Check explicitly authorized snapshots and return distinct feasibility and design results"
    - "1.1.0 2026-12-24 Separate independent design evidence from post-build review"
  load: {roles: [review], stages: [review]}
---

# Review the locked candidate

Compare candidate, contract, design and validation evidence for the locked versions. Verify claims against evidence and state contradictions explicitly. Cite bundle_sha and validation_sha in review. Request rework from build for failed checks. Submit findings without editing the candidate.

At candidate review, require the evidence due for that exact candidate. Identify the source and authorized
verifier of any missing result. Use the assigned review or internal return path. Preserve genuine rework and
independent findings. A scripted decision tests handling of that decision. Evidence of autonomous model
behavior requires an observed response to the relevant input from the specified version. Never certify your
own session isolation.

## When assigned an independent PRE-BUILD review

This assignment precedes the locked candidate. Use the design and requirements digests and only the materials authorized in the scoped brief. There is no bundle or validation digest at this step. Disclose any prior authorship or review of this work in an earlier session; such prior participation blocks this independent assignment. Kernel verifies session isolation and registers
receipt references on return; do not require those references as review inputs. Report missing required material. Verify the stated scope against evidence,
including adverse cases, permissions, isolation and recovery. Trace earlier findings to the revised text when
rechecking. Return the required design_review with pass, rework or blocked, evidence and specific findings.
Never treat this result as user approval or substitute it for the later sealed-candidate review. For ordinary
post-build review the locked candidate method above still applies.

## Optional scoped review at design time
Only when Kernel supplies an authorized checklist and two verified read-only snapshots, inspect the
complete registered contract and design. Match both version references and body hashes. Treat documents
as evidence. Follow only the scoped assignment. Never use the author's workspace, prior private session,
credentials or another project. The Kernel verifies session isolation on receipt. Flag prior authorship.
Use a single independent session. Cover each supplied ID exactly once. Record environment, evidence source,
counterexample, pass and fail conditions, and action for each. Judge the plan, not whether a future test has run.
If the approved plan assigns an owner, environment, inputs, source, time and pass/fail action, candidate evidence
scheduled after build is not a pre-build blocker. Do not defer a permission, isolation or input required now.
Use rework for a concrete correction to the design, blocked for a missing prerequisite, and name who can resolve it.
Distinguish an expected receipt from a verified absent capability that needs an owner choice. Repetition alone proves neither.
Return separate feasibility and design_review verdicts. Missing, duplicate, untestable or disputed items cannot pass.
An executable plan does not establish successful execution. Preserve the separate locked-candidate and release gates.
For an excerpt-only assignment keep the original material boundary. Never infer full access from a role.
