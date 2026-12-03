---
name: stage-review-method
description: Review the locked candidate
metadata:
  version: "1.0.0"
  load: {roles: [review], stages: [review]}
---

# Review the locked candidate

Compare candidate, contract, design and validation evidence for the locked versions. Verify claims against evidence and state contradictions explicitly. Cite bundle_sha and validation_sha in review. Request rework from build for failed checks. Submit findings without editing the candidate.
