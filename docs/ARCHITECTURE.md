# Kernel architecture

The Kernel runs every project of the personal super assistant. A project has a vault
(`assistant-data/vaults/<project>/`: charter, agents, skills, files, run evidence) and two Discord channels:
#pm (requests, conversation with the PM agent) and #supervisor (cards, consultation with the Supervisor agent).

## Core principles (a change must keep all of them)
1. **One state owner.** Only `core/machine.py` changes task state; only `machine.py` and `kernel.py` write
   `core.runs`; only `cards.py` writes `core.interactions` (checked by `tests/core/test_core_rules.py`).
   Executors return result dicts; they never change state themselves.
2. **One cursor per active task.** An active task waits on exactly one thing: one run or one card item
   (`rules.CURSOR_RUN`, `invariants.py`). One active task per project; others queue.
3. **One card per project.** Everything that needs the user is an item on the project's single card in #supervisor.
   A handled or replaced item gets a new id, so old buttons are recognised as stale.
4. **Approvals are derived, never cleared by hand.** An approval stores the sha of what was approved
   (document revision, commit); it is valid only while the current sha still matches (`rules.approval_valid`).
5. **Claim in one statement.** `Kernel.claim` checks every execution condition in a single SQL statement;
   it first locks the candidate project, then rechecks all conditions in the claiming UPDATE so skill adoption cannot race a new Run.
   Leases expire and are recovered; a stale result (not the task's current cursor) is discarded.
6. **Contracts vs skills.** What Kernel code parses or relies on lives in `prompts/core/` and changes with the code.
   Skills are project-owned templates and can change freely.
7. **Kernel writes what follows from state.** Files that mirror database state (charter archive, iteration log,
   shared context, worktree cleanup) are written by `vault_sync.py` on the dispatcher's maintenance tick, each
   step idempotent.
8. **Each agent owns its skills and works in its own folder** (ROUND5). Skills live only in
   `agents/<agent>/.agents/skills/` (one copy per agent that uses a skill); no `.agents/skills` above an agent's
   folder and no `AGENTS.md` in a project (`skills.layout_problems`, checked at validation). A model call runs in
   the agent's folder, so Codex lists exactly that agent's skills; Kernel injects only the core skills of the
   current stage in full. Native discovery disables unselected project skills and bundled home skills; an explicit
   on-demand index uses the same selected set. Code-delivery build / review run in the
   task worktree and get Kernel's on-demand skill list instead.
9. **A task waiting for an owner decision for 7 days without user activity expires** (`Kernel.expire_idle_tasks`), so it never blocks the
   project's next task.

## Human decisions and technical dependencies

A task may keep its only cursor on a background dependency. This is an internal item on the existing
project interaction, including old external waits and candidate-validation waits. No new state or worker
is implied. The gateway uses the actionable subset for buttons, PM links, reminders and pending counts.
The status command reports the dependency. Technical waits do not expire as unanswered questions.
The maintenance tick records an overdue item once. Check the producer and recovery condition when a
project queue is blocked. A wait alone never dispatches a worker or polls a private system.
For an internal wait, vault sync checks one task-local checksum list, using the declared receipt_manifest
or a fresh handoff/SHA256SUMS.txt under the task work directory. Publish the list last by atomic rename.
Use simple folder names with letters, digits, underscores, dots or hyphens. Only a new manifest reference
and digest go to Supervisor. The machine rechecks the task, item and version under the project lock.
A notice is unverified and cannot change any approval, validation result or release gate.
External dependencies, user questions and candidate-validation waits keep their original routes.

For technical questions use handoff internal. Preserve real choices, explicit approvals and secret forms.
Staff checks use the authorized project roster. A scheduled agent's internal handoff records incomplete work
and a job observation, without inventing a user task. A current validation pass already recorded by Kernel
can trigger one evaluation for that validation. No person needs to find its identifier.

New information attached to the parked task in PM resumes Supervisor evaluation. Old open forms can
still deliver updates. Consultations stay separate. Verify the update, preserve corrections and offer a
normal Go when a new PM instruction requires review. Receipt alone cannot grant access or allow release.

The same public templates seed new projects and refresh unmodified copies on ready projects. Review
customized copies separately and adopt changed employee snapshots through the existing approval path.
A file refresh alone does not replace an approved runtime or update a scoped review authorization.

## Role lessons

Project setting `role_memory: "markdown"` publishes approved role lessons to each role's `memory/lessons.md`. The existing successful run stores the proposal, and a project approval event pins the run, key, action and reviewer message. The renderer can rebuild a missing or edited file from these records. Retain the referenced runs and events. This mode requires no role-memory-specific table at runtime. `role_memory: true` keeps the dedicated-table backend. Projects with existing lessons should retain their current mode until their history is explicitly migrated. The modes have independent histories. Unset or false disables prompt loading. Duties and permissions follow their own approval flows.

## Flow of a task
user message in #pm → triage (chat / start a task / route) → task `queued` → `supervising` (Supervisor proposes
the next step) → card item (user confirms) → `pm` (one PM turn of the current stage) → `supervising` → …
Stages: requirements → design → build → review → release (full track) or requirements → build → release (quick
track). Build output is a candidate bundle (file delivery) or a commit in the task's worktree (code delivery);
`validating` runs Kernel validation; release needs the user's approval; `publishing` applies it.
A project-creation task (`bootstrap`) only drafts its charter; approval creates the project. An on-demand
`evolution` task reviews the project and proposes follow-up tasks. Weekly scheduling requires explicit
`weekly_evolution: true`; existing explicit opt-ins remain valid.

`supervising` can also use the existing read-only employee question for one fact check after a completed PM turn.
That check holds the same task's sole cursor. Its result or unavailability returns to the original evaluation
with the latest task context. The employee receives the scoped question. The Supervisor retains the decision.

For a scoped independent design review, assess whether the plan is executable. Kernel verifies isolation and
records separate feasibility and design receipts. Future candidate evidence is not required before build;
permissions required now are not deferred. Only a current pass can lead to the existing build approval.
On the immediate review return, a same-design proposal with two blocked verdicts and all checklist items blocked
is not work by itself. With unchanged inputs, no design draft and no concrete edit from the originating revision,
Kernel parks one item on the original cursor, without dispatching a handoff. Later input, real rework, explicit
receipt waits and owner choices keep their routes. A verified scope or authority conflict is one owner decision,
not an inference from repeated blockage. Only invalid-result evaluation retries include the previous diagnostic,
in the dynamic prompt suffix; normal approvals, retry budget and project access are unchanged.

## Chief of Staff
A Chief of Staff is an independent project with `core.projects.kind=chief_of_staff`, not a third agent role.
Creation is approved through the normal charter/bootstrap flow, including its Discord category, PM/Supervisor channels
and gateway routing. `project_kind` in project.yaml is descriptive only. Existing projects remain business/kernel.
Evolution tasks freeze `review_profile` from database identity: project_review, kernel_maintenance or chief_of_staff.
CoS is excluded from the ordinary weekly scheduler; `/evolve` queues its bounded manual review. Pending/failed
projects are not scheduled. There is no operation task kind or permanent active task. Identity grants no cross-project
read/write access. Portfolio content uses Project Access; without a policy its business-content coverage is unknown.
The ordinary routing directory exposes public registration only (name, purpose and charter routing section), independently
of Project Access. CoS may prepare one handoff for an explicit user request; the user approves before it is sent. A PM target enters the target project's normal PM triage, while a Supervisor target receives a consultation; target projects retain task ownership and no forwarding follows. read_portfolio_snapshot provides bounded current
catalog/summary pages, policy revision, observation time, omissions and continuation. Every page rechecks lease, expiry,
active/ready status and policy; a changed revision invalidates the cursor. Background archives are not exported in P1.
Kernel maintenance separately receives platform counts without goals, messages, errors or private background. Legacy raw
digest and shared-candidate scans are disabled; authorizations must be configured explicitly, never inferred from
share_with_kernel. CoS uses the public operation/evolution templates for its own outputs, and observes targets without
operating them. Template rollout compares Kernel version plus shipped template fingerprint, preserving customized copies.
Shared background has one Kernel-owned source and is injected read-only wherever load rules apply. CoS maintains organization/user facts, technical environment and conventions by proposing section updates through the normal approval card; Kernel remains the sole writer. No private-background migration or automatic health archive is enabled. The first live CoS uses CHIEF_OF_STAFF_CHARTER.md through normal bootstrap. The platform project is kind kernel, never a portfolio business target. See CHIEF_OF_STAFF_PLAN.md.

## Modules (`src/assistant_kernel/core/`)
| Module | Role |
|---|---|
| `kernel.py` | API used by gateway and dispatcher: receive messages, card actions, claim/complete/fail runs, digests |
| `machine.py` | the state machine: every transition, card item and run enqueue |
| `rules.py` | stage moves, approvals, creation parameters — pure functions |
| `cards.py` | the per-project card |
| `dispatch.py` / `dispatch_main.py` | claims runs and executes them; maintenance tick (lease recovery, evolution schedule, vault sync, job runtime), each step isolated so a failing one never stops claiming |
| `executors/` | `pm` (PM turns), `supervisor`, `triage`, `delivery` (validation, publish), `bootstrap`, `job`, plus helpers (`common`, `state` ledger, `digest`) |
| `tools.py` | the MCP tool server for model turns; every call checks the run's lease |
| `drafts.py` | task documents as drafts edited through tools, saved as immutable revisions at turn end |
| `skills.py` / `agents.py` | skill loading by `metadata.load` rules; agent config loading |
| `skill_updates.py` | project skill-adoption batches, verified full-directory baselines, guarded writes and recovery; disabled without an approved policy; see SKILL_ADOPTION.md |
| `gitdelivery.py` | code delivery: worktrees, Kernel commits, tests on the commit, fast-forward publish |
| `runtime.py` / `jobs.py` | released `jobs.yaml` (vault top level; code delivery: repository root on main) → scheduled jobs and supervisord services of projects |
| `vault_sync.py` | Kernel's idempotent file writes that follow from state; template rollout per Kernel version (D24); imports commits made outside tasks into the change stream; pushes project history to GitHub |
| `projectgit.py` | each project folder (and each folder it may write to) is a repository: snapshot before a release, commit after it, private GitHub remote via `gh` |
| `projectmap.py` | the project map `map.yaml` (one index entry per file; every product Python file listed), checked at validation, `map_lookup` tool |
| `models.py` | the model settings `assistant-data/config/models.yaml`: profiles, default profile, profile per role; merged into each agent's config at load time (0.46.1) |
| `credentials.py` | the project's credentials `runtime/credentials.json`: look first, ask with a `credential` question, never in the conversation |
| `gateway/` | Discord gateway: messages, cards, buttons, text commands (`/status /pending /cancel /evolve /jobs /iterations /grants /secrets /models`); `setup.py` checks a bot token for the dashboard |
| `i18n.py` | text and language rules (ROUND6): interface text from `i18n/en.yaml`, the English headings Kernel parses (older Chinese headings still found), contract placeholders (`{{heading:key}}`), the language note that makes models reply in the user's language |
| `sql/` | migrations, applied in order, never edited after applying |

## Contract and interface boundaries

The packaged v1.2 registry is a pinned schema/library surface, not the catalogue used to register current MCP tools or HTTP routes.
`services/contracts.py:ContractRegistry` verifies manifest hashes, resolves document selectors and validates explicitly requested
schemas. Its current consumers include the v3 document reader (`services/document_runtime.py:TaskDocumentService.read`) and
schedule-definition validation (`services/validation_runner.py:_validate_schedule`). Neither consumer registers public tools.
Keep the pinned JSON and manifest unchanged when correcting interface documentation.

The current MCP surface is defined by `core/tools.py:build_server`, selected by `core/executors/common.py:effective_tools` and
exposed through `harness/mcp_config.py:compile_mcp`. Registration filters the invocation allowlist; initialization, project scope
and the current Run lease are enforced by the tool wrapper. Successful tool output is not human approval. The 36 source
registrations are a union, not the number exposed to every invocation. HTTP routes are explicitly mounted by `api/main.py`
from `api/dashboard.py` and `api/host.py`; MCP names do not automatically become HTTP endpoints.

### Registry-to-implementation reconciliation (0.46.5)

The 39 `registry-v12.json.public_interfaces` names have the dispositions below. **Retained definition** means that no current
public entry point implements that named v1.2 contract in this tree; it does not assert that the feature was once implemented,
is promised for a future release, or is absent from all internal code. **Retired** is supported by `docs/ROUND4_PLAN.md` section 3.
Related implementations are navigation aids, not aliases or evidence of schema compatibility.

| Registry interface | Current disposition and relevant implementation |
|---|---|
| assess_external_directory | Retained definition; no current public directory-assessment contract. |
| control_runtime_unit | Retained definition; `core/jobs.py` and `core/runtime.py` operate released manifests through a different protocol. |
| control_schedule | Retained definition; current job controls are not the old ScheduleControlReceipt protocol. |
| current_conversation_route | Retained definition; gateway routing does not expose the old RouteView interface. |
| delete_candidate_file | Current same-name MCP; candidate receipt differs (see below). |
| get_authorized_workspace | Current same-name MCP; workspace view differs (see below). |
| get_project_map | Retired; current `map_lookup` searches the file index. |
| get_system_config | Retained definition; configuration modules do not expose the old ConfigView contract. |
| list_authorized_tree | Current same-name MCP; filtering semantics and result differ (see below). |
| list_project_changes | Retired; `list_iterations` reads business iterations, not the old ChangePage contract. |
| list_project_credentials | Retained definition; `list_credentials` returns current credential metadata, not the old view. |
| list_recent_history | Current same-name MCP; project scope and result differ (see below). |
| list_runtime_units | Retained definition; current manifest/job inventory is a different interface. |
| list_schedule_ticks | Retained definition; no current public tick-page contract. |
| list_schedules | Retained definition; no current public schedule-page contract. |
| preview_schedule | Retained public definition; `services/schedule_time.py:preview` is internal arithmetic with different arguments. |
| project_file_ops | Retained definition; separate workspace/candidate tools do not implement the old batch protocol. |
| project_task_status | Retained definition; internal Kernel task queries are not this public contract. |
| query_project_map | Retired; `map_lookup` is not the old component query protocol. |
| query_project_operations | Retained definition; current operations/evolution flows do not expose the old OperationPage contract. |
| queue_project_task | Retained definition; `core/kernel.py:Kernel.receive` is not the old task-admission protocol. |
| read_authorized_file | Current same-name MCP; bounded file read, without general v1.2 request/return validation. |
| read_change_diff | Retired; iteration/history tools do not expose the old DiffView contract. |
| read_map_component | Retired; `map_lookup` does not return the old component view. |
| read_project_document | Current same-name MCP; defaults and document view differ (see below). |
| refresh_project_map | Retired; no current public map-refresh operation. |
| register_runtime_unit | Retained definition; released `jobs.yaml` replaces this role through a different admission path. |
| register_schedule | Retained definition; released job schedules are not the old registration contract. |
| request_operation_report | Retained definition; no current public WorkRequestReceipt contract. |
| resolve_runtime_config | Retained definition; current configuration resolution does not expose the old ConfigBinding contract. |
| run_project_action | Retained definition; jobs and `host_submit` are not the old ExecutionAdmission contract. |
| run_status | Retained definition; internal Run state is not a public v1.2 run-status endpoint. |
| runtime_unit_status | Retained definition; runtime/service status uses the current manifest/job model. |
| schedule_status | Retained definition; current job status is not the old schedule-status contract. |
| set_operation_monitor_policy | Retained definition; no current public policy_ref protocol. |
| submit_project_python | Retained definition; current script jobs do not implement PythonSubmitRequest. |
| write_candidate_file | Current same-name MCP; candidate receipt differs (see below). |
| write_operation_document | Retained definition; `edit_task_document` is a stage-bound draft operation, not this DocRef writer. |
| write_runtime_document | Retained definition; current draft/candidate publication is not this DocRef writer. |

Seven names overlap; six entries are explicitly retired; the other 26 are retained definitions without a matching current
public contract. The seven overlapping names do not establish full compatibility:

| Same-name MCP | Material v1.2 compatibility boundary |
|---|---|
| get_authorized_workspace | The current view omits old authority/profile/context/loading fields, adds stage_permissions, and supplies resource_guide only when requested. |
| list_authorized_tree | The current view does not supply soft_filters_applied; include_soft_excluded does not alter current filtering and soft_excludes is empty. |
| read_authorized_file | The success view has the old FileReadView fields, but the tool imposes a 2 MiB cap and clamps max_bytes; old Args schemas are not generally applied. |
| write_candidate_file | The current receipt uses original_sha256 and lacks old expected_before_sha256, manifest_ref and status fields. |
| delete_candidate_file | The receipt has the candidate-receipt differences above and does not return the old candidate/manifest Vault URIs. |
| read_project_document | max_bytes has a current default; the current view lacks old actual_scope and coverage fields. |
| list_recent_history | Both accepted scope values retain project-wide semantics; the current result lacks old project_id and withdrawn_sources_filtered fields and adds count/truncated. |

The wrapper's `error_payload` uses exception-class error codes and does not supply the old ToolError effect_status/receipt_refs.
Thus even matching success fields do not make a complete Returns contract compatible. Integrations must use the current
signature, documented scope and implementation response, not infer compatibility from name equality.

### Current MCP tools outside the v1.2 public registry

These 29 tools and the seven same-name tools above account for all 36 registrations.

| Current owner | Tools |
|---|---|
| `core/project_access.py`, access requests via `core/kernel.py` | read_portfolio_snapshot, list_workspace_projects, list_accessible_projects, read_project_catalog, read_project_summary, list_project_history, list_project_documents, read_cross_project_document, list_project_tasks, request_project_access |
| `core/drafts.py` | read_task_document, edit_task_document |
| `core/kernel.py`, `core/iterlog.py` | list_iterations |
| `core/host_operations.py` | host_capabilities, host_submit, host_status |
| `core/skill_updates.py` | list_skill_updates |
| `core/projectmap.py` | map_lookup |
| `core/tools.py`, `services/candidate_bundle.py` | read_task_candidate |
| `core/credentials.py` | list_credentials, get_credential |
| `core/model_plan.py`, `core/model_gateway.py`, `core/models.py` | kernel_model_preflight, kernel_model_call, kernel_model_catalog |
| `storage/project_runtime.py` | vault_list, vault_read_text |
| `model_providers/volcengine.py` | volcengine_model_status, volcengine_generate, volcengine_ocr |

When reviewing an interface change, reconcile both sets, inspect arguments/results and scope, and run the existing tests for
the changed entry point. Do not enforce equality between the sets or introduce a second runtime registry for documentation.

## Network and filesystem policy boundaries

Kernel allows outbound network access for model turns, including read-only Design, bounded
operation workspaces and generation workspaces. Fresh and resumed turns apply the same policy.
Filesystem permissions govern which paths each turn may read or write. Scoped Kernel tools
control access to project credentials. Network availability also depends on the deployment.

## Dispatcher resource and recovery boundaries
`CORE_MODEL_CAP` is a per-dispatcher limit for PM, Supervisor, triage and agent jobs. Script jobs and service
restarts remain claimable when model capacity is full. This is not a cross-process model quota.
Lease recovery rechecks expiry after locking the project and run. Script cancellation stops its POSIX process
group and tolerates an already-exited group; this is cleanup, not a sandbox or proof that a disconnected writer
has stopped. Automatic execution recipes remain outside this change's verified capability boundary.

## Acceptance-test boundaries for the current core
The S20 credential boundary is enforced by `Kernel.store_secret_answers`: the value is written to the project credential store, while the queued run input and recorded card/message/event paths receive only the `get_credential` note. The regression in `tests/core/test_scenarios.py` checks the value against the project store and scans the run input, messages, task events, runs and task ledger for the sentinel value.

S22 is covered by `tests/core/test_pm_executor.py:test_s22_config_change_between_turns`, which changes the PM role file between two turns and verifies the resumed turn loads the new role and skills. S18 remains outside the current scope while no runtime product unit is published; its skip is explicit and does not assert that runtime questions are implemented. The real 0.45.9 directory-contract upgrade remains an environment-dependent evidence test; deterministic local adoption, blocking, preservation and rollback tests remain part of `tests/core/test_skill_updates.py`.

## Processes (supervisord in the AI container)
`kernel-core-dispatcher`, `kernel-core-gateway`, `kernel-api` (health/version and the dashboard at `/dashboard`), plus
project services `proj-<project>-<service>` registered by the job runtime. Deploy: `scripts/deploy.ps1` (the user runs it).
Deployment is forward-only for 0.46.4: read-only migration preflight, backup-tool check, stop Kernel writers, database
backup and Supervisor configuration snapshot, then install/migrate/start. Before production installation changes, an
aborted backup restarts the original services; thereafter failure stops Kernel services and retains recovery artifacts
for forward repair. No old-wheel downgrade or automatic database restore. Backup archive listing checks structure, not
restore completeness. Backups include the configured database, which may be shared: a manual restore needs a separate
impact decision. Full packaged tests remain required; no new Docker images or containers for verification.

## Languages (ROUND6)
The interface is English: Kernel's own text (cards, buttons, notices, commands, the dashboard, files Kernel writes into
projects) comes from `i18n/en.yaml`, never from literals in code. Contracts, skills, roles and templates are English. Every
model turn ends with a language note: models reply in the language the user writes in (the latest message, otherwise the
language the user mostly writes in, otherwise English), and the text of documents follows it, while document headings stay
in English — the parser also accepts the Chinese headings of older documents.

## Model routing and prompt usage
Models v1 remains readable; v2 adds role/stage routes, provider protocol records and project purpose bindings.
Agent explicit fields remain exceptions. Plans, catalog and execution share models.route. Product calls use
model_gateway through released purposes; Codex remains the agent harness. Ordinary API providers need no CLI.
Release approval freezes the plan profiles; successful publication activates bindings idempotently before closing.
Operation uses an independent consultation model-change card for existing project purposes. Global policy and
embedding migrations remain tasks. No automatic vendor fallback or speculative installation is included.
Fixed role/output rules precede mutable context. The language reminder stays at the end for compatibility and is
also in the fresh-session fixed prefix. PM resumed deltas are preserved. Context occupancy, invocation usage and
session totals have separate metadata; repair calls preserve individual receipts. Unknown usage remains unknown.
Adapter/configuration readiness is not a real capability test or measured cache saving. Non-Agent release gates require
a successful gateway receipt bound to model, endpoint and credential revision; review still evaluates output quality.
Operation switches require the same existing capability evidence; unverified targets use the product build preflight.
Setup reuses existing credentials, and a different account/endpoint uses a new provider instance. Explicit routing
endpoints precede stored regional endpoints, which precede catalog defaults. Product chat supplies stable system rules
to protocol-aware cache policies; dynamic input is excluded from cache keys. Provider-reported usage determines hits.


## Bounded PM operation delivery (implementation, not production activation)

Operation is `kind=delivery`, `execution_mode=operation`, `track=quick`, with a recorded originating user message.
Migration 0016 gives all existing tasks `standard`; it does not enable projects. The database project setting
`operation_execution: true` opts in; explicit `daily_operations: false` still disables the new entry path.
Database-owned project identity, Project Access and configured tool restrictions remain authoritative.

- Idle PM triage answers small questions directly or creates bounded operation work. Busy or waiting triage separates
  conversation, supplements and independent work; independent operation tasks queue behind the single active cursor.
- Analysis starts at `operate`, with a fresh invocation-specific workspace, outbound network access subject to deployment policy, no subagents and no
  credential-value, host-submit or model-call tools. Analysis outputs from prior attempts are marked as incomplete
  evidence until checked. The report includes artifact paths/hashes; the task and existing change stream retain references.
  Report completion does not replace the project's released operational baseline.
- Maintained-file changes use a short `task_contract` with an exact `operation_scope`: effect, file targets and verification.
  Kernel binds execution authority to the user message and brief revision. Authorized steps can advance automatically;
  expanding previously recorded targets requires a card bound to the new brief. Identity/config, migrations, schedules,
  deployment and external-root changes require the standard flow. Semantic changes still require PM/Supervisor judgment:
  a path allowlist alone cannot establish that arbitrary code is a small change.
- Build reuses candidates or a task worktree. Entering a new build drops previous implementation/validation evidence.
  Validation binds the candidate and operation authority; release always requires the final user decision. Scope checks
  use the actual bound Git commit or a hash-matching resealed candidate manifest. Source publication does not deploy Kernel.
- Eight automatic PM turns are allowed per budget. Completed reports and validation-ready work can finish at the boundary;
  further work requires a continuation card. User continuation opens another bounded budget without erasing turn history.
- Legacy evolution remains read-only/proposal-only. Standard full/quick tasks retain their existing approval rules.

Skills share one role/stage/purpose selection for injected text and the native disable list. References and scripts enter
the session fingerprint; changed effective skills/config start a new session. Analysis always starts fresh because its writable
root changes per invocation. Selection and discoverability are recorded; native body reads and business effectiveness are
not inferred. Tool configuration narrows the offered set and skills never grant tools. The real CLI probe verified a disabled
project skill and rejected a sibling-directory write; this is narrower evidence than a complete security audit.

Public operation, continuity, implementation, supervision and capability-maintenance methods support daily work.
Kernel maintenance remains capability-gated; CoS methods remain database-kind-gated and cannot operate target projects.
Project skill creation uses the same scoped build/validation/final-release path, with representative, non-trigger and invalid
input cases. Template installation now records support-file fingerprints; unchanged copies can adopt updated support files,
customized copies stay intact, and previously deleted skills stay deleted. Legacy support baselines are handled conservatively.

Deployment and real Kernel/CoS PM pilot conversations are separate acceptance evidence. No production setting or template
copy is changed merely by editing this source. See sections 17–19 of the PM operation plan for the dated evidence and handoff.

Verification handoff (2026-11-18): final source collection has 661 cases; results reconciled across initial batches and corrective
runs are 659 passed and two existing skips, with no unresolved failure/setup error. This is not a single uninterrupted green
suite. The last compatibility run passed 85 cases; the final rebuilt wheel passed 38 targeted operation/harness cases, not the
entire packaged suite. Normal fixture discovery worked in the isolated environment; this does not establish the root cause
of the historical fixture issue on a different invocation. The working source/tests and pyproject match the tested release
snapshot after line-ending normalization, excluding two generated egg-info metadata differences.

The candidate still identifies as 0.46.5 with schema core6.0016 and is not the deployed 0.46.5/core6.0015 artifact. Before
production publishing, assign an unambiguous release identity and run the normal full packaged release gate on that exact
candidate. Live pilots, explicit project opt-in, migration/deployment checks and post-deployment loading remain pending.
The current handoff does not assert all O01–O18 business acceptance criteria have passed.
