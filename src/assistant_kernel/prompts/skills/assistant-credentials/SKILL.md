---
name: assistant-credentials
description: How to look up, ask the user for, name and use project credentials (logins, API keys) — look before you ask, store them in the project's credential store, never write them into any document.
metadata:
  version: "1.4.0"
  load: {roles: [pm, supervisor], on_demand: true}
  changelog:
    - "1.4.0 2026-12-03 Clarify direct reuse of matching credentials for authorized work"
    - "1.3.0 2026-11-18 Keep Supervisor and operation credential inspection metadata-only"
    - "1.2.0 2026-11-16 Model vendor keys are not project credentials: they are asked with model_setup and kept by Kernel (assistant-model-routing)"
    - "1.1.0 2026-10-23 Written in English, the skills' source language; what the user reads follows the user's language (ROUND6, 0.46.0)"
    - "1.0.1 2026-10-20 Clarified how credentials reach jobs.yaml jobs; no longer promises automatic environment injection from product.yaml"
    - "1.0.0 2026-10-18 New (ROUND5 R5.2): one credential store per project, runtime/credentials.json; look before you ask"
---

# Project credentials

## Where credentials are
Each project has one credential store (`runtime/credentials.json`, managed by Kernel) that belongs only to it. Each
credential has a key, a value, the service it is for, its purpose, who uses it (used_by), when it was updated and where it
came from.

## Look before you ask
Check this project's `list_credentials` for the service and purpose.
- For a matching credential, the executor reads it by name when the authorized action needs it. No separate approval is needed. Supervisor, triage and bounded operation use metadata only.
- No match: ask in the user's language with `needs_input` and a `credential` question containing `key`, `service` and `purpose`. Kernel saves the answer from the card so the task can continue.

## Model vendor keys are not project credentials
Keys for model vendors (Qwen / Bailian, DeepSeek, OpenRouter, any OpenAI-compatible endpoint …) never go into this store
and are never asked with `credential`. Kernel keeps one per vendor for the whole installation and no tool returns it; plan
model use and ask for setup with `model_setup` by assistant-model-routing. If the user offers such a key in a message, do
not repeat or store it; point to the model setup question instead.

## Naming
- key uses lowercase letters, digits and underscores, preferably `<service>_<purpose>`, such as `binance_api`,
  `ib_account`, `smtp_report`.
- service names the system clearly (with the address or environment, such as "Binance mainnet"); purpose says what it is
  used for, so it is recognisable at a glance later.

## Rules of use
- A credential's value never goes into requirements, designs, reports, the map, code, logs or any message; documents name
  only the key.
- Pass values through the executor's supported private input. A `product.yaml` entry does not inject a secret into a `jobs.yaml` script or service. If the input is unavailable, report that failure without asking for the same credential again.
- When a credential stops working (login fails, access refused), name the key in the report and let the user update it;
  never guess or try other accounts.
- Supervisor: when the user asks which credentials are saved, answer with `list_credentials`; when the user wants one
  deleted, tell them to send `/secrets delete <key>`.
