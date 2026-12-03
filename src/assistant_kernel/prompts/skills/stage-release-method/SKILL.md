---
name: stage-release-method
description: Coordinate a verified release
metadata:
  version: "1.0.0"
  load: {roles: [release], stages: [release]}
---

# Coordinate a verified release

Match the supplied candidate, review and validation references. Summarize the release scope, verification, unresolved risks and recipient. Return bundle_sha, review_sha and validation_sha for the decision card. Only the user approves release and only Kernel publishes the approved version.
