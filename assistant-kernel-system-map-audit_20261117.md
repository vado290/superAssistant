# Assistant Kernel System Map Audit

## Staged remediation update — 2026-11-18

This update supersedes the current-status statements in the original 2026-11-17 snapshot below. The original snapshot is retained as historical evidence, not as a second current verdict. User authorization: implement the agreed minimal plan in stages, check each stage, proceed automatically when checks pass, and ask about unresolved decisions. The audit skill supplies the review method; the user's implementation authorization permits the documentation changes described here.

**Current verdict: CONDITIONAL PASS.** Production alignment and interface traceability are now evidenced. Packaged regression evidence is recovered; independent source-mode regression and current locked-version verification are now completed as recorded below. No runtime-code defect requiring an immediate patch was established by this scoped continuation. Complete Product business acceptance and fresh external capability verification are still open; neither is silently waived. No P0 or confirmed P1 business incident is established. The remaining findings are evidence gaps, not proof of failed production behavior.

| Finding | Current disposition | Evidence and remaining acceptance |
|---|---|---|
| AK-01 | Closed for the observed code/schema/process alignment | Production reports 0.46.5/core6.0015; all three Kernel Supervisor programs RUNNING; 15 migration hashes match, no pending migration; all 166 packaged source files match normalized source bytes. The only source file omitted from the package is core/sql/README.md, consistent with SQL-only package data for that directory. This is not end-to-end business acceptance. |
| AK-02 | Source-mode and current locked-version evidence completed; explicit test limitations retained | Independent source-mode coverage reconciles all 630 collected cases across 58 modules: 626 passed and four existing skips. The initial run had 145 fixture-discovery setup errors; all affected cases passed after explicitly loading core.conftest. All 72 unique active lock/constraint entries match the test environment and pip check passes. Default fixture discovery remains unresolved; skipped behavior and fresh hash-pinned environment reconstruction are not claimed as verified. |
| AK-03 | Documentation repair implemented | docs/ARCHITECTURE.md now classifies all 39 registry names and all 35 MCP tools, explains seven same-name semantic differences, six explicit retirements and 26 retained definitions, and names the real consumer and registration chains. No JSON contract, hash manifest, runtime signature or permissions changed. |
| AK-04 | Runtime/Agent/Skill inventory completed; Product acceptance remains partial | Four registered projects, eight management Agents, 133 per-Agent Skill copies, 131 template matches and two project-owned copies. Live jobs, release manifests and grants were enumerated. Existing artifacts and externally authorized repositories have not been traced comprehensively to approved business requirements; no complete Product count or business PASS is asserted. |
| AK-05 | Current scope and gate prerequisites established; live verification pending | Zero released non-Agent purposes, seven provider entries with keys present but zero capability-evidence receipts, one registered host device with four historical successes. Zero running Runs and no approved build model-plan rows in the two open tasks. No new external call or host operation was made. |

### Verified baseline and production snapshot

The current checkout is `main` at `eaa351d`; the original runtime release is `9d34457` (0.46.5). `git diff 9d34457 HEAD --stat` lists seven documentation additions only. The previously untracked model-selection directory and this audit report were preserved. Production Python is 3.10.18. The `/version` request returned HTTP 200 with version 0.46.5 and schema core6.0015. Supervisor reported kernel-api, kernel-core-dispatcher and kernel-core-gateway RUNNING. No claim is made that the legacy `/health/ready` proves current dispatcher readiness; the deployment procedure uses version plus Supervisor state.

Production reads used a connection with `default_transaction_read_only=on` and bounded statement timeout; `SHOW transaction_read_only` returned `on`. The migration ledger contains 15 entries, all compatible with current migration bytes under the migrator's LF/CRLF rules. There are no pending migrations. Source-to-package comparison covered 167 source files: 166 present and equal, one non-runtime README not packaged, no extra package files. Runtime code in both production and test environments matches the current source.

All four projects are active and lifecycle-ready, imported through `legacy_import`; database identity is one kernel and three business projects, with no chief_of_staff project. Two tasks await user input: kernel at requirements and youtube-finance at operate. There were zero queued/running Runs in the observed aggregate; historical failed Runs were not retried. The observed outbox contains 86 sent messages and no pending/failed outbound rows. This describes the observation only, not transport quality or future stability.

### Recovered regression evidence

The retained validation manifest identifies wheel `assistant_kernel-0.46.5-py3-none-any.whl`, SHA-256 `699a50efb20e46b1c099941dd9be8e8eef41fa85505ff76d447c506840f13343`; current wheel bytes match that digest. The validation source snapshot matches all 167 source-package files and all 62 test-tree files, with no missing, changed or extra files. The 62 test-tree files include helpers; they are not 62 independently collected test modules. Static function counts and parametrized pytest case counts measure different things.

| Retained batch | Cases | Passed | Skipped | Failed/errors | Exit |
|---|---:|---:|---:|---:|---:|
| resume-batch-0 | 160 | 160 | 0 | 0/0 | 0 |
| resume-batch-1 | 150 | 150 | 0 | 0/0 | 0 |
| resume-batch-2 | 146 | 143 | 3 | 0/0 | 0 |
| resume-batch-3 | 174 | 173 | 1 | 0/0 | 0 |
| Total | 630 | 626 | 4 | 0/0 | all 0 |

The runner used the existing test venv, the copied test tree, `--noconftest -p core.conftest`, and `PYTHONPATH` pointing to copied tests, not src. Therefore these are **packaged-code tests**, not two independently executed source and wheel suites. Their XML and exit codes were read in this continuation; the whole suite was not rerun for documentation-only changes. Previous interrupted bulk runs are not counted as passes. The four skip reasons are: post-MVP deferral, rebuild phase 3 ingress/cards, rebuild phase 2 executors/dispatcher, and an unavailable historical release fixture. Their appropriateness has not been re-approved here, and they remain outside executed coverage. At that earlier continuation, separately recorded source-mode and locked-environment validation remained open. The follow-up below supplies those two evidence sets, with fixture-discovery and skip limitations explicitly retained.

### Independent source-mode follow-up — 2026-11-18

Authorized scope: complete source regression using the existing Linux AI container and test interpreter, then update this report. Source baseline is `eaa351d64ccac56cb97aa3a694b483f33ea09bc3`, version 0.46.5. A fresh working-copy snapshot contains 315 tracked files, including 167 source files and 62 test-tree files. All copied bytes match a SHA-256 manifest; the existing documentation edit was included as a working-copy change, not represented as committed content. A post-run comparison found no changes to these snapshot files.

The interpreter is Python 3.10.18 in the existing test venv. An initial command inherited container Python paths and resolved pydantic 2.10.3 from the base environment, producing dependency conflicts. Clearing PYTHONHOME and replacing inherited PYTHONPATH with the snapshot's src/tests paths resolves pydantic 2.13.5 from the test venv. Under this controlled environment, all 72 unique active requirements from kernel.lock, test.lock and both referenced constraint files match installed versions; pip check exits 0. No dependency was installed or upgraded. This verifies current installed versions and declared dependency compatibility, not a clean installation from hash-pinned artifacts; the repository locks do not specify artifact hashes.

Collection used normal conftest discovery, explicit pytest_asyncio.plugin, disabled automatic third-party plugin loading, and no pytest cache. It collected 630 node IDs across 58 test modules with exit 0. Four batch import receipts resolve assistant_kernel directly under the snapshot's src directory, not the installed wheel. Test data and credential paths point at isolated temporary locations; the existing fixtures create UUID-named temporary PostgreSQL databases and remove them in teardown.

The first four execution batches returned exit 1: 481 passed, four skipped, 145 setup errors, zero assertion failures. Every setup error was a missing core fixture (kernel, kernel_settings or fake_harness). Only those 145 affected node IDs were rerun with `--noconftest -p core.conftest`, preserving the source path, dependency environment and test code. All four recovery runs exited 0. Automatic fixture-discovery failure was not fully diagnosed, so the unmodified default command is not represented as passing. The explicit fixture-loading invocation is the verified workaround; no conftest, test, production code or project pytest configuration was changed.

| Batch | Collected cases | Initial passed | Initial skips | Initial setup errors | Recovery passed / exit | Final unique passed |
|---|---:|---:|---:|---:|---|---:|
| 0 | 160 | 117 | 0 | 43 | 43 / 0 | 160 |
| 1 | 150 | 124 | 0 | 26 | 26 / 0 | 150 |
| 2 | 146 | 110 | 3 | 33 | 33 / 0 | 143 |
| 3 | 174 | 130 | 1 | 43 | 43 / 0 | 173 |
| Total | 630 | 481 | 4 | 145 | 145 / all 0 | 626 |

Reconciliation compares each collected node ID with its final JUnit result, replacing only the corresponding setup-error attempt with its recovery result. There are no missing or extra final cases: **626 passed, four skipped, zero final failures and zero unresolved execution errors**. These are final per-case results across recorded attempts, not a single uninterrupted zero-error run. The original failed attempts and exit codes remain in the evidence.

The four original skips were re-evaluated in the staged follow-up. Two are now executable regression cases and passed; two remain explicit, bounded skips:

- `test_s20_credential_never_reaches_model_or_logs`: **passed** after removing the phase-3 placeholder. It verifies the credential value is stored in the project credential store while the redacted note, rather than the value, is used in the queued run input and recorded messages, events, runs and task ledger.
- `test_s22_config_change_between_turns`: **passed** after promoting the existing real executor coverage (`test_s22_config_change_between_turns` in `tests/core/test_pm_executor.py`) from an unlabelled test to the S22 case. It verifies that a changed role file is loaded on the resumed turn without invalidating the session.
- `test_s18_runtime_question_shares_the_card`: remains skipped with the narrower reason that runtime product units are not currently enabled or published. It is outside the current deployed scope, rather than an unimplemented ordinary task-card regression.
- `test_real_0459_directory_contract_first_adoption_in_isolated_projects`: remains skipped only when the trusted 0.45.9 release wheel is unavailable. Deterministic adoption, preservation, idempotence, blocking and rollback behavior is covered by the local release-fixture tests; the remaining gap is evidence for an actual 0.45.9 package upgrade.

The targeted follow-up run completed with **2 passed and 2 explicitly skipped**, with no failures. These results do not repair the unresolved default fixture-discovery behavior, and they do not turn the runtime-unit or real-0.45.9 evidence gaps into passes. No runtime code, migration or production configuration was changed.

Retained Linux evidence is under `/tmp/kernel-source-0465-20261118-5b2931c9/`: `source-manifest.json`, `preflight.json` (all 72 dependency rows), `collection.json`, `groups.json`, four `batch-*-import.json` receipts, original batch and recovery XML/log/exit files, exact recovery node lists, and `summary.json` with coverage reconciliation and evidence hashes. Temporary storage is not a durable archive. The local source snapshot preparation and runner scripts were task-temporary artifacts. The staged follow-up added regression assertions and updated this report and `docs/ARCHITECTURE.md`; no production service, runtime code, migration, business database table, model call, external message, deployment or commit was changed.

Overall CONDITIONAL PASS is retained because Product acceptance and fresh external capability verification remain open. The independent source-mode/current-dependency evidence remainder is now supplied; this does not waive the default-command and skipped-coverage limitations above.

### Live inventory and collaboration evidence

| Project | Database kind / delivery | Management Agents | Skill copies | Matching shipped templates | Other copies |
|---|---|---:|---:|---:|---|
| kernel | kernel / git-repo | 2 | 38 | 38 | 0 |
| kernel-v12-validation | business / vault-files | 2 | 31 | 31 | 0 |
| trading-risk-bot | business / vault-files | 2 | 33 | 31 | 2 trading-risk-guardrails@1.0.1 copies, no shipped template |
| youtube-finance | business / vault-files | 2 | 31 | 31 | 0 |
| Total | 4 projects | 8 | 133 | 131 | 2 project-owned |

Each project records rollout version 0.46.5 and the current full template-set fingerprint. Content comparison excludes the installation stamp but includes YAML metadata, body and support-file hashes. No layout-rule violations were found. Both project-owned guardrail copies were preserved; absence from the shipped template set does not establish an error. These checks establish content identity/layout, not full-context loading, actual adherence or business-rule completeness for all copies.

There are no current vault jobs.yaml files and no jobs.yaml on the kernel repository's configured main branch. The only core.jobs rows are one retired job and one retired service in kernel-v12-validation; there are no enabled runtime units and no current project service among the observed Supervisor processes. No runtime_manifest_published events were found. These facts do **not** imply that all Products are absent: youtube-finance has an operational baseline and an artifacts directory; kernel-v12-validation has scripts/docs; trading-risk-bot has knowledge and project-owned skills. Product can also live in authorized external locations. This continuation did not audit their complete contents or approved business acceptance.

Directory-grant metadata contains five active and five revoked file grants. One revoked historical grant refers to butler-maintenance, which is not among current projects; historical retention alone is not a defect. There are zero Project Access policies and zero access requests; ordinary directory grants must not be described as portfolio access. No policy or grant was added, revoked or broadened.

### Model and host capability boundary

The current kernel-models.v2 file contains 14 configured profiles, role/stage routes, and empty released-purpose dictionaries for all four projects. Seven provider records have enabled keys present and zero capability-evidence records; key values, URLs and credential revisions were not emitted. No gateway capability is described as verified merely because a key exists. Existing successful Agent Runs are historical execution evidence, not a fresh check of every current route or of output quality, accounting or cache benefit. Legacy direct-provider tools are a separate path and remain live-unverified in this continuation.

The registered windows-pc device authorizes youtube-finance for obs.status and obs.scenes. The production ledger contains two succeeded operations of each action, latest on 2026-11-07 (database timestamps retained in tool evidence). No operation is presently running. Those historical receipts do not prove present connectivity or OBS readiness.

A new host query requires a current authorized Run lease (`core/host_operations.py:authorize`). A model preflight requires a current build-stage scope and approved model-plan row (`core/tools.py:kernel_model_preflight`). Neither prerequisite exists in the observed open tasks. Creating a new business task, choosing its purpose, or changing the state of a task awaiting the user is a scope decision to confirm; it is not an audit convenience. No direct provider call, fabricated lease, credential rewrite or synthetic business record was used to bypass the gate.

### Implemented changes, checks and remaining decision

Changes are limited to this report and the interface-boundary/reconciliation section of docs/ARCHITECTURE.md. The original report's contradictory 'FAIL for audit evidence' label is corrected to CONDITIONAL PASS: missing evidence alone is not a proven implementation failure. The report's historical sections are explicitly marked as such. No registry/schema bytes, Python code, migrations, skills, model routes, database rows or deployment files were changed.

Stage checks: the interface inventory was cross-read against actual consumers and registration; production evidence used enforced read-only transactions; retained regression totals and current package/source identities were compared; project-copy comparisons used existing read-only fingerprint functions. Final document checks are recorded by the completion message, not assumed before execution.

Remaining decision: establish the authorized business scope for deeper Product acceptance and a new live capability-validation task, or explicitly defer that work while retaining CONDITIONAL PASS. AK-02 now has independent source-mode and current-dependency evidence; its default fixture-discovery and four skipped-coverage limitations remain explicit. These are not silently waived and not prerequisites for publishing the documentation repair itself.

Evidence locations: `docs/ARCHITECTURE.md` (contract tables); `src/assistant_kernel/services/contracts.py` (manifest, schema and document readers); `src/assistant_kernel/core/tools.py` (MCP registration and preflight gates); `core/host_operations.py` (device and lease checks); `/tmp/kernel-release-0465-20261117/manifest.json`, `resume-batch-{0..3}.xml`, matching `.exit` and `.log` files (retained Linux evidence). Current production reads and comparisons are recorded in this conversation's tool execution history. This continuation created only temporary inspection scripts outside the workspace; scripts were streamed into the existing container and wrote no container audit files. No deployment, commit, external message, deletion or new model/host operation was performed.

---

## Original snapshot — historical, superseded by the update above

Audit date: 2026-11-17 17:05 Asia/Shanghai
Source root: `H:\AI\assistant-kernel`
Source baseline: branch `main`, HEAD `9d34457`, version `0.46.5`, schema `core6.0015`
Audit mode: read-only static inspection plus repository-local test collection and focused test attempt
Deployment identity: not directly inspected in this audit; historical release evidence is cited separately and is not treated as live proof

## Overall verdict

**CONDITIONAL PASS.** The current source provides a coherent Kernel control core and the major Product/runtime and Agent/Skill handoffs are implemented with strong static boundaries. The audit cannot reach PASS because the current production state, live project/product inventory, active configuration, database contents, deployed process versions, and real external-channel/model behavior were not verified in this run. The repository test suite also could not execute from this Windows checkout because its declared runtime assumptions are Linux-oriented and several dependencies/runtime facilities were unavailable locally.

No current P0 was confirmed from the inspected evidence. The highest current findings are P1 evidence/deployment gaps, not confirmed production incidents.

| Layer | Verdict | Reason |
|---|---|---|
| Kernel control core | CONDITIONAL PASS | State, cursor, card, lease, approval, recovery, and ownership boundaries are implemented and statically consistent; full runtime regression was unavailable here. |
| Product/runtime framework | CONDITIONAL PASS | Jobs, services, candidate validation, publish, host operations, model gateway, and CoS/Project Access paths exist; actual Product inventory and live outcomes are unknown. |
| Agent/Skill collaboration | CONDITIONAL PASS | Agent loading and per-agent skill folders are implemented; 29 template skills are present, but project-copy adoption and every live load path were not enumerated. |
| Deployment/live evidence | CONDITIONAL PASS (evidence incomplete) | Current deployment and database state were not inspected directly in this original snapshot; the local Windows test path was blocked. Missing evidence did not establish a production failure. |

## Baseline and scope

The governing audit contract is the installed `assistant-kernel-system-map` skill. Its requirements were applied as follows:

- The current workspace, source, tests, contracts, migrations, deployment files, and relevant audit records were inspected.
- The audit did not modify source, configuration, database, deployment, credentials, external systems, or business state.
- Existing untracked user documents were preserved. At audit start, Git reported `main...origin/main [ahead 3]` and an untracked model-selection folder; the final status still showed that untracked folder. No commit, reset, checkout, deploy, or cleanup was performed.
- Historical reports were used only as evidence about prior validation and prior findings. They were rechecked against the current 0.46.5 source where a current conclusion depended on them.
- No assumption was made that source code, a historical release note, a passing fixture test, or a successful process start proves live business correctness.

The scope covered:

1. Kernel entry points, state ownership, task/run/card flows, leases, recovery, approvals, delivery, and deployment.
2. MCP tool registration and invocation scope, workspace authorization, project access, host operations, and model gateway paths.
3. PM, Supervisor, triage, product-agent jobs, Chief of Staff, Project Access, and runtime job/service coordination.
4. Skills, Agent configuration loading, template rollout, project map coverage, contracts, migrations, and relevant tests.
5. Current evidence gaps and the smallest repair/verification plan.

Excluded from live claims: production database contents, production environment variables, current Supervisor process identity, current active projects and Product manifests, live Discord channels, live model calls, live host devices, and external provider quality/cost/cache behavior.

## System map

### Runtime entry points and processes

The package exposes these executable entry points in `pyproject.toml`:

- `assistant-kernel-api` → `assistant_kernel.api.main:run`
- `assistant-kernel-migrate` → `assistant_kernel.core.migrate:run`
- `assistant-kernel-core-dispatcher` → `assistant_kernel.core.dispatch_main:run`
- `assistant-kernel-core-gateway` → `assistant_kernel.core.gateway.discord_app:run`

`deploy/supervisord.conf` declares `kernel-core-dispatcher`, `kernel-core-gateway`, and `kernel-api`, with dynamically included project service configurations. The dispatcher owns claiming, executor execution, maintenance, lease recovery, vault synchronization, runtime synchronization, scheduled jobs, and service checks according to enabled flags. The gateway owns Discord routing, inbound deduplication, card interaction, card display synchronization, and outbound delivery. The API exposes health/version/dashboard and the host executor API.

The source declares a forward-only deployment path in `scripts/deploy.ps1`: build one wheel, test it, perform migration preflight and backup checks, stop Kernel writers, back up the configured database and Supervisor configuration, install/migrate/start, and require all `kernel-*` processes plus `/version` to become ready. Historical release notes state that this path was used for 0.46.4, but that historical record does not prove the current 0.46.5 deployment.

### Main business flow

```mermaid
flowchart TD
    U[PM or Supervisor message] --> G[Gateway route and user/channel authorization]
    G --> R[Kernel.receive: persist and deduplicate]
    R --> M[machine.user_input / consult]
    M --> T[triage or task queue]
    T --> S[Supervisor run]
    S --> C[one project card]
    C --> P[PM turn]
    P --> S
    P --> V[Kernel validation]
    V --> S
    S --> A[release approval]
    A --> X[publish run]
    X --> E[iteration, baseline, outbound result, next queued task]
```

A project has one active task, one project card, and one current cursor. The task state machine creates the next queued run or card item when it changes state. Executors return result dictionaries and do not directly change task state. Kernel transaction methods apply results after checking the run lease and current state.

### State and authority

| Object or rule | Authoritative owner | Evidence | Status |
|---|---|---|---|
| Task state, stage, documents, approvals, PM session, cursor transitions | `core/machine.py` | `docs/ARCHITECTURE.md:8-13`; `core/machine.py:55-74,114-169` | Implemented; statically checked |
| `core.tasks` writes | `core/machine.py` | `tests/core/test_core_rules.py:10-30` | Implemented; structural test exists |
| `core.interactions` writes | `core/cards.py` | `docs/ARCHITECTURE.md:8-9`; ownership test | Implemented; statically checked |
| `core.runs` writes | `core/kernel.py` and `core/machine.py` | `docs/ARCHITECTURE.md:8-9`; ownership test | Implemented; statically checked |
| Run claim/lease | `Kernel.claim`, heartbeat, recovery | `core/kernel.py:733-775,807-846` | Implemented; static evidence; runtime not live-verified |
| Approval validity | hash-derived `core/rules.py` functions | `core/rules.py:140-163,179-228` | Implemented; pure rules are testable |
| Project card and stale item identity | `core/cards.py` and `Kernel.act` | `core/kernel.py:250-264`; architecture principle 3 | Implemented; static evidence |
| Project Access policy revision | `ProjectAccessService` and access SQL | `core/project_access.py:266-294`; `0011_project_access.sql` | Implemented; focused tests exist |
| Model route and released purpose binding | `core/models.py`, `model_plan.py`, `model_gateway.py` | `models.py:95-174`; `model_plan.py:240-261`; `model_gateway.py:36-49` | Implemented in current tree; focused tests exist |
| Project map completeness | `core/projectmap.py` validator | `core/projectmap.py:56-85`; current check found 79 required Python files and zero omissions | Implemented for the repository map; project maps live outside this repository were not inspected |

## Workflow, state, and recovery findings

### Task and card lifecycle

`machine.to_supervising`, `to_pm`, `to_awaiting`, `to_validating`, `to_publishing`, and `to_bootstrapping` each update task state and create the next run or card cursor. `rules.CURSOR_RUN` and `invariants.violations` check that active tasks have exactly one expected cursor. SQL adds unique indexes for one active task per project, one open card per project, one running run per mutex, and one running run per task (`core/sql/0001_core6.sql:63-95,111`).

Stale and racing outcomes are handled in the Kernel path: claims lock the candidate project and repeat predicates in the claiming update; PM inputs are pinned to the claimed run; result handling checks the held claim; expired leases are rechecked after project locking; non-idempotent job lease loss becomes `result_unknown` rather than an automatic retry; publish is never blindly retried (`core/kernel.py:733-846`).

### Delivery and approval

Full delivery follows requirements → design → build → review → release. Quick delivery follows requirements → build → release. Approval validity is derived from document and bundle hashes, and release review requires a matching review baseline and validated bundle (`core/rules.py:123-228`). Candidate file writes are scoped to the current run and candidate area; publish is a separate executor and release state.

This is a strong static alignment with the declared architecture. It remains **unverified** for a current production task because no live task, run, card, or release record was inspected.

### Runtime jobs and services

The runtime path reads the released manifest, rejects unreleased or invalid manifests, synchronizes `core.jobs`, cancels queued runs when a job is paused/retired/changed, preserves the current schedule when appropriate, uses request-key idempotency for manual runs, and checks service status through the configured runtime control (`core/jobs.py:45-90,130-203,218-288`). Script jobs run in a new process group with a timeout and cancellation cleanup; agent jobs are read-only and return their final text; service restart jobs validate output (`core/executors/job.py:41-74,95-140`).

The current code addresses several risks documented in older operation audits. Those older findings must not be copied into the current report as unresolved without current reproduction.

### Outbound messages and cards

The gateway uses `begin_delivery` before transport send and marks known failures or long-undeliverable messages accordingly (`core/gateway/service.py:215-254`). The current implementation includes a possible-duplicate path for messages whose previous attempt is unresolved. Card display synchronization retires stale items and uses immutable item IDs; a stale click is rejected by Kernel. Actual Discord transport behavior and send/record crash windows were not exercised here.

## Agent, Skill, MCP, and handoff audit

### Agent loading

`AgentLoader` requires project `layout_version: 2`, exactly one matching published agent configuration, `agent-config.v2`, a non-archived/non-disabled agent, and a role file loaded from the agent folder (`core/agents.py:56-104`). `executors.common.load_agent` then selects project-local skills and shared context according to role, stage, purpose, task kind, capability, and database project kind, and resolves the model route through `models.resolve` (`core/executors/common.py:67-89`).

The skill matcher requires all role/capability/task-kind/project-kind constraints and accepts a stage or purpose match when those are present (`core/skills.py:63-80`). Project skills live under each agent’s own `.agents/skills` directory; template installation and update logic preserve customized or unproven copies and use content/support-file fingerprints (`core/skills.py:87-126,240-363`).

The source repository contains 29 template `SKILL.md` files. Their metadata includes both always-loaded and on-demand selection rules; the inventory did not normalize every inline YAML front matter field into a separate count, so exact effective selection remains a runtime/context question. Project-local copies were not enumerated because they live in the external data root.

### MCP tools

`core/tools.py` registers 35 tool decorators and exposes only tools included in the invocation’s allowed set. Each non-initializing call checks that the invocation has initialized its scope and that the current run still has the claim token, running status, not-cancelled flag, and unexpired lease (`core/tools.py:40-129`). The server is named `kernel-core-tools` and explicitly states that successful tool output is not human approval (`core/tools.py:94-103`).

The registered tool families include:

- Workspace initialization, tree listing, and bounded file reads.
- Candidate writes/deletions with hash/state guards.
- Task document reads/edits and iteration/history reads.
- Project Access portfolio/catalog/summary/task/document reads and access requests.
- Host capabilities, operation submission, and operation status.
- Skill-update status, project map lookup, credentials metadata/read, and model catalog/preflight/call.
- Legacy Volcengine generation/OCR tools.

The current source and tests show strong lease and scope boundaries. The full contract JSON contains a larger public-interface registry than the current `core/tools.py` MCP server; the registry is a separate contract/library surface and was not treated as proof that every listed interface is currently registered. This is a compatibility/documentation boundary that needs an explicit owner if both surfaces are meant to be equivalent.

### Project Access and Chief of Staff

Project Access policies represent bounded, read-only project content access. They cannot encode writes, filesystem grants, routing, task dispatch, or publishing (`core/project_access.py:1-6,184-212`). Requests are source-project and live-run bound, idempotent, expiring, and presented as a source-project card (`core/kernel.py:103-148`). Policy revisions use CAS and invalidate stale cursors. The current tests cover denial, expiry, revocation, tamper detection, paging invalidation, request deduplication, and no target writes (`tests/core/test_project_access.py:107-263`).

Chief of Staff is database-owned through `core.projects.kind`, uses the normal PM/Supervisor and card/task rules, is excluded from ordinary weekly evolution scheduling, and reads portfolio content only through the bounded Project Access service. The current CoS plan explicitly says live bootstrap/channel creation is not established by source code alone. The historical plan records a prior 0.46.4 deployment and an unfinished live CoS bootstrap; this audit does not claim that the CoS project, policy, or Discord channels now exist.

### Host operations

Host operations currently expose fixed read actions such as `obs.status` and `obs.scenes`. Submission requires a registered device policy, a project-authorized action, a live run lease, bounded/schema-validated arguments, and a request key. Claim rechecks the run lease and capability policy; the device receives a one-time operation token; result reporting is token-checked and terminal results are not overwritten. Artifact import is size- and SHA-256-bound to the operation and writes only under a generated project-relative path (`core/host_operations.py:21-28,44-80,83-126,142-223`). The focused host tests cover authorization, idempotency, lease loss, replay journal, TLS URL checks, MCP/API roundtrip, revision changes, side-effect policy, and artifact integrity (`tests/core/test_host_operations.py:40-290`).

## Business-obligation ledger

| Obligation | Current implementation | Evidence state | Alignment |
|---|---|---|---|
| One task state owner and one active cursor | Machine transitions, SQL indexes, invariant checker | Static source plus structural tests; no live DB | aligned / unverified live |
| User approval stays tied to current content | Hash-derived approval checks and review baseline | Static source; pure-rule tests and focused flow tests exist | aligned / unverified live |
| Run claims are exclusive and recoverable | Project lock, single SQL claim, mutex/task uniqueness, heartbeat, recovery | Static source; focused tests referenced in repository | aligned / unverified live |
| Project Access is bounded and read-only | Policy schema, CAS revisions, expiring requests, target-side read service | Static source plus focused tests | aligned |
| CoS has separate identity and no direct target writes | Database kind, capability filter, access service, grant rejection | Static source plus CoS tests and historical validation records | aligned / live unverified |
| Host executor is bounded and auditable | Device/action policy, lease, capability revision, operation token, artifact digest | Static source plus focused tests | aligned / live unverified |
| Model plan reaches route and release binding | `model_plan` uses `models.route`; release captures and activates frozen bindings | Current source plus focused `test_model_routes` content | aligned / live unverified |
| Product jobs follow released manifests | Release-gated manifest sync, job state, runtime control | Static source; live product manifests unknown | partial / live unverified |
| Skills are loaded according to project-local rules | Agent loader, skill matcher, per-agent folders, rollout fingerprinting | Static source; live project copies unknown | partial / live unverified |
| Current production state matches this source | Not inspected in this audit | No current API/database/process snapshot | unverified |
| Full current regression passes in the declared environment | Not run successfully here | Windows collection reached 154 tests but failed during collection | evidence gap |

## Current findings

### AK-01 — P1, deployment/evidence gap: current production alignment is not established

**Trigger:** The audit is asked to map the current system, but the current production database, environment configuration, Supervisor state, active projects, Product manifests, deployed wheel, and live external integrations were not inspected in this run.

**Consequence:** Source-level alignment cannot be promoted to a live PASS. A source change, deployed version, migration ledger, project copy, or runtime configuration may differ without being visible here.

**Evidence:** `AGENTS.md:7-16` distinguishes the deployed production version from the worktree; `src/assistant_kernel/api/main.py:27-59` defines health/version but was not queried; `docs/CHIEF_OF_STAFF_PLAN.md:184-207` records that historical release evidence itself had open live CoS acceptance and that source validation is not live provisioning evidence.

**Minimal action:** Run the existing read-only release verification against the deployed instance: `/version`, readiness, Supervisor process/version state, migration ledger hashes, active project/lifecycle inventory, runtime jobs/services, and pending runs/outbox. Compare the deployed wheel/source revision with `9d34457` and record the time window. Do not alter production state as part of the audit.

**Acceptance:** A timestamped snapshot ties deployed code, migration ledger, process set, active projects, and enabled runtime manifests to one release identity. Rollback: none; this is read-only evidence collection.

### AK-02 — P1, evidence gap: the current test suite is not executable from this Windows checkout

**Trigger:** `PYTHONPATH=src python -m pytest tests --collect-only -q -p no:cacheprovider` collected 154 tests but ended with 41 collection errors. The focused attempt also failed collection because `fcntl` is unavailable on Windows and `PIL` was unavailable; other collection errors reported missing timezone data.

**Consequence:** This audit has no current pass/fail result for the repository’s 513 discovered test functions. The errors do not prove the Linux production environment fails, but they prevent a local full-suite acceptance claim.

**Evidence:** `AGENTS.md:13-16` declares a Linux/container-oriented PostgreSQL test path; `src/assistant_kernel/core/model_secrets.py` imports `fcntl`; `docs/CHIEF_OF_STAFF_PLAN.md:90-103,143-159,184-199` records that the intended Linux/container validations have historically been the relevant release gates.

**Minimal action:** Run the declared locked test command in the existing Linux/AI validation environment with `PYTHONPATH` and `PYTHONHOME` cleared as the deployment records require. Separate pass, fail, skip, and error counts, and retain the exact source revision and environment versions.

**Acceptance:** Full installed-wheel suite and source suite results are recorded for the current 0.46.5 revision, with no collection errors and no unclassified environment substitutions. Rollback: none.

### AK-03 — P2, contract/evidence gap: the JSON registry and current MCP implementation have different apparent interface sets

**Trigger:** `src/assistant_kernel/contracts/registry-v12.json` lists a broad public interface registry, while `core/tools.py` currently registers 35 invocation-scoped MCP tools with a different set of names and shapes.

**Consequence:** A reader or integration may treat a registry entry as implemented when it is only part of the contract/library surface, or may fail to discover an implemented tool through the registry. This is a traceability risk; the audit did not prove a runtime failure.

**Evidence:** `registry-v12.json:64-220` lists public interfaces such as `control_runtime_unit`, `register_schedule`, `queue_project_task`, and `submit_project_python`; `core/tools.py:139-512` shows the current MCP registrations. `contracts/manifest.json:1-10` pins hashes and implementation revision 10 but does not establish runtime registration equivalence.

**Minimal action:** Add or maintain one explicit mapping table stating which registry interfaces are implemented by the current MCP server, which are legacy/other transport, and which are planned. Validate that mapping during release checks. Reuse existing contract files; do not add a second registry.

**Acceptance:** Every registry interface is classified as registered, implemented through another named entry point, retired, or planned, with versioned evidence. Rollback: remove only the mapping/check if it proves too broad; no business behavior change.

### AK-04 — P2, coverage gap: live project Product and Agent-copy inventory is incomplete

**Trigger:** The repository contains the Kernel runtime and templates, but Product manifests, live project Agent configurations, project-local skill copies, adopted versions, and active grants live in the external data root and were not enumerated.

**Consequence:** The audit can establish the framework’s declared/implemented behavior but cannot count actual Products, Agent instances, skill copies, runtime jobs, or deployed handoff edges. A template-level result must not be presented as a complete business-system map.

**Evidence:** `core/agents.py:71-104` loads live files from `ProjectRuntimeManager`; `core/skills.py:96-126,240-363` stores project-local copies under each Agent; `core/jobs.py:93-101` discovers active projects from the database and synchronizes their released manifests. `docs/map.yaml:51-59` explicitly distinguishes project data from this source repository.

**Minimal action:** In a separate read-only map pass, enumerate active/ready projects, database kinds, Agent configs, project skill copies and fingerprints, grants, released manifests, services, and recent run/iteration evidence. Keep private content out of the report; record counts and IDs only where appropriate.

**Acceptance:** Coverage ledger reports Product, Agent, Skill-copy, runtime-unit, and major-flow counts with source location, time window, and unknowns. Rollback: none.

### AK-05 — P2, live capability gap: external model/provider and host capability claims remain unverified in the current environment

**Trigger:** The model gateway reports adapter/configuration/readiness and records evidence, but this audit did not run live provider calls, inspect active credentials, or exercise a live host device. The host path is implemented and tested with fixtures/mocks.

**Consequence:** A configured route or a passing mock test does not prove the selected provider/model, endpoint, prompt-cache behavior, usage accounting, or host adapter works in the deployed environment.

**Evidence:** `core/model_gateway.py:17-33,44-109` distinguishes adapter, configured, parameters-complete, callable, and verified states; `core/model_catalog.py:67-74` lists capability entry points; `core/host_operations.py:58-80` and `host_client/runner.py:61-68` define capability and TLS boundaries. Historical model audit records explicitly distinguish focused tests from real vendor calls.

**Minimal action:** For each released non-agent purpose, run the existing approved preflight or smallest safe capability probe in the intended environment and record route, provider, endpoint identity, credential revision, success/failure class, and usage evidence without exposing keys. For host operations, run one authorized read-only operation against a registered test device or mark it unverified.

**Acceptance:** Required capabilities have current successful evidence or remain explicitly unknown and blocked by the existing gate; no configuration listing is counted as a live capability test. Rollback: retain the previous released route if a probe fails.

## Repair plan

### Necessary for the next audit closure

1. Run a read-only deployed-state snapshot for code/version, migrations, processes, projects, Products, jobs/services, and pending work.
2. Run the full locked Linux/container test suite for the current 0.46.5 source/wheel and classify all results.
3. Produce the external project/Agent/Product inventory with counts and evidence timestamps.
4. Reconcile the contract registry with current MCP/API/runtime registrations and record the classification.
5. Verify only the released model and host capabilities needed by current Products; retain unknown states as unknown.

### Can remain deferred

- Building a new persistent map/cache is unnecessary for this audit. The current source map and report are sufficient until an explicit maintenance authorization exists.
- Automatic cross-provider fallback, a new operation task platform, a new billing database, and a new skill distribution framework are outside the evidence-backed repair need.
- Live CoS bootstrap/channel creation should remain a separate approved operational action; source implementation and tests do not create it.

### Acceptance and recovery boundaries

The next audit should report static, automated, deployed, and live-verified evidence separately. A successful process start, file write, or mock transport is evidence only for that step. Production deployment should continue to use the existing forward-only backup/migration/recovery procedure; this audit does not authorize or perform deployment.

## Coverage ledger

| Category | Checked | Total / unknown | Static | Automated | Deployed | Live |
|---|---:|---:|---:|---:|---:|---:|
| Repository source Python files | 91 inventoried | 91 | yes | no | no | no |
| Map-required Python files | 79 | 79 | yes | validator rule available | no | no |
| SQL migrations | 15 | 15 | yes | migration tests exist in repository | no current DB check | no |
| Test files | 62 | 62 | yes | collection attempted | no | no |
| Test functions discovered | 513 | 513 | yes | not executed successfully here | no | no |
| MCP tool registrations | 35 decorators | 35 current registrations | yes | focused MCP tests exist | no | no |
| Skill templates | 29 | 29 | yes | selected behavior tested in repository | no project-copy inventory | no |
| Agent roles in Kernel flow | PM, Supervisor, triage, product-agent job | 4 flow classes | yes | focused tests exist | no | no |
| Core executors | 7 registered run types | 7 | yes | executor tests exist in repository | no | no |
| Project Products | not enumerated | unknown | partial | no current inventory | no | no |
| Live Agent/Skill copies | not enumerated | unknown | partial | no current inventory | no | no |
| Current deployed processes/config | not inspected | unknown | no | no | no | no |
| Current database/lifecycle state | not inspected | unknown | no | no | no | no |
| External provider calls | 0 | unknown | no | mocks/fixtures only in this run | no | no |
| Live host operations | 0 | unknown | no | fixture/integration code inspected | no | no |

The counts above are audit-scope counts, not claims that the whole business system contains only these objects. The unresolved totals are deliberate and are the main reason for the CONDITIONAL PASS verdict.

## Evidence index

- **E01** — `docs/ARCHITECTURE.md:7-32,34-60,62-126`: core principles, task flow, CoS boundaries, dispatcher/process/model boundaries.
- **E02** — `src/assistant_kernel/core/sql/0001_core6.sql:5-123`: projects, messages, tasks, runs, interactions, events, and uniqueness constraints.
- **E03** — `src/assistant_kernel/core/machine.py:55-74,114-201`: state ownership, cursor creation, close and next-task activation.
- **E04** — `src/assistant_kernel/core/kernel.py:733-846`: claim locking, pinned input, result completion, heartbeat, lease recovery, unknown job outcome.
- **E05** — `src/assistant_kernel/core/rules.py:123-228`: approval validity, review baseline, stage gates, and release eligibility.
- **E06** — `src/assistant_kernel/core/project_access.py:110-212,266-348`: canonical read-only policy, expiry, target rules, CAS policy writes, and request idempotency.
- **E07** — `src/assistant_kernel/core/tools.py:40-129,139-512`: invocation scope, lease checks, allowed-tool registration, workspace/project/host/model tool families.
- **E08** — `src/assistant_kernel/core/host_operations.py:21-28,44-80,83-126,142-223`: device/action policy, argument bounds, live-run authorization, operation tokens, and artifact integrity.
- **E09** — `src/assistant_kernel/core/models.py:49-174` and `src/assistant_kernel/core/model_plan.py:50-204,240-261`: unified route selection, capability availability, gate checks, frozen release bindings.
- **E10** — `src/assistant_kernel/core/jobs.py:45-90,130-203,218-288` and `src/assistant_kernel/core/executors/job.py:41-140`: released runtime manifest, job state, idempotency, script/agent/service execution.
- **E11** — `src/assistant_kernel/core/agents.py:56-104` and `src/assistant_kernel/core/skills.py:63-80,87-126,240-363`: Agent loading, skill matching, per-agent layout, template rollout and customization protection.
- **E12** — `src/assistant_kernel/core/projectmap.py:56-85`: map coverage validator; current repository check found 79 required Python files and no omissions.
- **E13** — `src/assistant_kernel/core/gateway/service.py:43-98,105-166,170-254`: inbound channel/user routing, message deduplication, card interactions, card display, and outbound delivery.
- **E14** — `src/assistant_kernel/api/main.py:22-59`, `deploy/supervisord.conf`, `scripts/deploy.ps1`: health/version, process declarations, forward-only deployment and recovery path.
- **E15** — `tests/core/test_core_rules.py`, `tests/core/test_project_access.py`, `tests/core/test_host_operations.py`, `tests/test_model_routes.py`, `tests/core/test_chief_of_staff.py`: focused structural and boundary test evidence; not current live evidence.
- **E16** — `docs/CHIEF_OF_STAFF_PLAN.md:90-207`: historical release/validation evidence, explicit distinction between source tests, deployment, and live CoS provisioning, and current release-gate limitations.
- **E17** — Current commands: Git status/log, file inventory, map-rule check, test collection, focused test attempt. The focused/full Windows attempts were blocked during collection; no business test pass count is claimed for this audit.

## Final audit statement

The current 0.46.5 source is structurally coherent around the Kernel’s central control rules, and the major read/write, lease, approval, Project Access, host-operation, model-route, and Agent/Skill boundaries have direct implementation evidence. The appropriate current acceptance level is **CONDITIONAL PASS** because the evidence ledger is incomplete at the deployed and live layers, the live Product/Agent inventory is unknown, and the declared full regression suite was not executable from this Windows checkout. The next closure step is evidence collection in the intended Linux/container environment, followed by explicit reconciliation of the deployed state and live Product inventory.
