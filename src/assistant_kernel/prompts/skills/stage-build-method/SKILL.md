---
name: stage-build-method
description: Prepare authorized text candidates
metadata:
  version: "1.0.0"
  load: {roles: [build], stages: [build]}
---

# Prepare authorized text candidates

Read the current task basis and approved design. Limit changes to authorized files. For each text candidate record its relative path, expected baseline and replacement content. Record performed tests and their results separately from proposed tests in markdown. Return changes to Kernel for sealing and validation.
