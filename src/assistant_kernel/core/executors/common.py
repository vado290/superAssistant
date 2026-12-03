"""Shared executor helpers: agent files, prompt text, documents, JSON output and the model call."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from pathlib import Path
from typing import Any


from assistant_kernel.harness.base import AgentTurnRequest, AgentTurnResult
from assistant_kernel.core import drafts, i18n, prompt_cache, rules, skills as skill_rules
from assistant_kernel.core.agents import AgentConfig, AgentLoader
from assistant_kernel.services.document_runtime import TaskDocumentService
from assistant_kernel.storage import ProjectRuntimeManager

PROMPTS = Path(__file__).parents[2] / "prompts" / "core"
AUTH_SYNC_SECONDS = 20   # how soon a login refreshed during a model call reaches the other projects

# Tools available in the MVP (plan D3); a project's own tool list can only narrow this.
MVP_TOOLS = frozenset({
    "get_authorized_workspace", "list_authorized_tree", "read_authorized_file",
    "write_candidate_file", "delete_candidate_file",
    "read_project_document", "list_recent_history", "read_task_candidate",
    "vault_list", "vault_read_text",
    "volcengine_model_status", "volcengine_generate", "volcengine_ocr",
    "read_task_document", "edit_task_document", "list_iterations", "map_lookup", "list_credentials",
    "get_credential", "list_skill_updates", "host_capabilities", "host_submit", "host_status",
    "kernel_model_catalog", "kernel_model_call", "kernel_model_preflight",
})
PROJECT_ACCESS_TOOLS = frozenset({"read_portfolio_snapshot", "list_workspace_projects", "list_accessible_projects",
    "read_project_catalog", "read_project_summary", "list_project_tasks", "list_project_history", "list_project_documents", "read_cross_project_document", "request_project_access"})
CANDIDATE_TOOLS = frozenset({"write_candidate_file", "delete_candidate_file"})
# Kernel's own document protocol for PM turns: granted whenever offered, a project's tool list does not narrow it.
DOCUMENT_TOOLS = frozenset({"read_task_document", "edit_task_document"})
# Platform tools every model turn gets (among those its executor offers) whatever the project's own tool list says:
# the initialising tool (every other tool needs it called first), recent conversation, the change stream (ROUND4),
# the map and the credentials (ROUND5). An empty tool list (Supervisor) therefore means "platform tools only".
PLATFORM_TOOLS = DOCUMENT_TOOLS | PROJECT_ACCESS_TOOLS | {"read_task_candidate", "get_authorized_workspace", "list_recent_history", "list_iterations", "map_lookup",
                                   "list_credentials", "list_skill_updates",
                                   "host_capabilities", "host_submit", "host_status", "kernel_model_catalog", "kernel_model_preflight"}
READ_ONLY_TOOLS = MVP_TOOLS - CANDIDATE_TOOLS - DOCUMENT_TOOLS - {"volcengine_generate", "volcengine_ocr", "kernel_model_call", "kernel_model_preflight"}
OPERATION_READ_ONLY_TOOLS = READ_ONLY_TOOLS - {"host_submit", "host_status", "get_credential"}


def effective_tools(offered: frozenset[str], configured) -> tuple[str, ...]:
    """The tools a model turn gets: what its executor offers, narrowed by the agent's config list (platform tools stay)."""
    return tuple(sorted(offered & (set(configured) | PLATFORM_TOOLS)))


def prompt_text(name: str) -> str:
    """A contract from prompts/core with its {{heading:key}} placeholders filled (the English headings Kernel parses)."""
    return i18n.fill((PROMPTS / f"{name}.md").read_text(encoding="utf-8").strip())


def agent_home(settings, project_id: str, agent: str) -> Path:
    """An agent's own folder: its working directory, so Codex finds exactly its skills (ROUND5 D2)."""
    return ProjectRuntimeManager(settings.data_root).ensure(project_id).vault_root / "agents" / agent


def path_note(vault: Path, agent: str) -> str:
    return (f"## Paths\n\nYour working directory is `agents/{agent}` (your skills are in it; Codex lists them). The "
            f"project root is `{vault}`; relative paths in this text (such as `runs/…`, `knowledge/…`) are relative to the "
            "project root; prefer the Kernel tools for reading and writing project files.")


def load_agent(settings, project_id: str, role: str, *, stage: str | None = None, purpose: str | None = None,
               task_kind: str | None = None, native: bool = True,
               project_kind: str = "business") -> AgentConfig:
    """The project's live agent files plus the skills and shared context its load rules select for this run.
    `native`: the run works in the agent's own folder (False only for a code-delivery worktree)."""
    loader = AgentLoader(settings)
    agent = "manager" if role == "pm" else "supervisor"
    config, files = loader.load(project_id, f"project:{project_id}:{agent}")
    vault = loader.runtime.ensure(project_id).vault_root
    capabilities = skill_rules.project_config(vault)["capabilities"]
    if project_kind == "chief_of_staff":
        # Identity grants the CoS its platform-bounded coordination and shared-background proposal methods.
        # It still has no target-project write, runtime or directory capability.
        capabilities = (capabilities - {"kernel_maintenance"}) | {"project_management", "shared_context"}
    selection = skill_rules.select(vault, settings.data_root, role=role, stage=stage, purpose=purpose,
                                   capabilities=capabilities, task_kind=task_kind, project_kind=project_kind)
    # Explicit index and native discovery share the same selected collection.
    skills_text = selection.render(vault, native=native)
    if native:
        skills_text = "\n\n".join(part for part in (path_note(vault, config.agent_id), skills_text) if part)
    from assistant_kernel.core import models   # model settings: config/models.yaml (0.46.1)
    config, _ = models.resolve(settings, "triage" if purpose == "triage" else role, config,
                               project_id=project_id, stage=stage, purpose=purpose)
    return AgentConfig(**{**config.__dict__, "skills_text": skills_text,
                          "skill_labels": tuple(selection.labels),
                          "config_sha256": skill_rules.digest([*files, *selection.files]),
                          "selected_skill_paths": tuple(str(p) for p in selection.files if p.name == "SKILL.md"),
                          "disabled_skill_paths": tuple(str(s.path) for s in skill_rules.project_skills(vault)
                                                        if s.path not in selection.files)})


def capabilities(settings, project_id: str) -> frozenset[str]:
    vault = ProjectRuntimeManager(settings.data_root).ensure(project_id).vault_root
    return skill_rules.project_config(vault)["capabilities"]


def parse_json_object(text: str) -> dict[str, Any] | None:
    """Read the single JSON object a model was asked to return (tolerates a code fence)."""
    stripped = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", (text or "").strip())
    start, end = stripped.find("{"), stripped.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(stripped[start:end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def write_document(settings, project_id: str, task_id: str, run_id: str, kind: str,
                   payload: dict[str, Any], actor: str, *, actor_id: str | None = None) -> dict[str, Any]:
    ref = TaskDocumentService(settings).write_revision(
        project_id=project_id, task_id=task_id, document_kind=kind.replace("_", "-"),
        document_schema=f"core-{kind.replace('_', '-')}.v1", payload=payload, status="submitted",
        actor_type=actor, actor_id=actor_id or actor, run_id=run_id, reason=f"{kind} submitted in run {run_id}")
    return {"kind": kind, "sha256": ref["sha256"], "uri": ref["uri"], "ref": ref}


def read_document(settings, project_id: str, document: dict[str, Any]) -> str:
    """Markdown body of a stored core document ('' when unreadable)."""
    return drafts.revision_markdown(settings, project_id, document)


USER_PROFILE = "user-profile.md"    # per project, one section per user; Kernel appends on requirements approval
DOMAIN_BRIEF = "domain-brief.md"    # the latest approved industry research
PROFILE_HEADING = "## Current user profile (project-local working summary, user corrections take precedence)\n\n"
BRIEF_HEADING = "## Industry brief (knowledge/domain-brief.md; mind its dates and validity)\n\n"


def knowledge_text(settings, project_id: str, name: str) -> str:
    """A file under the project's knowledge/ folder; empty when it does not exist."""
    path = ProjectRuntimeManager(settings.data_root).ensure(project_id).vault_root / "knowledge" / name
    return path.read_text("utf-8").strip() if path.is_file() else ""


def current_profile(settings, project_id, message):
    from assistant_kernel.core.profile import summary
    if not message or message.get("project_id") != project_id or not message.get("user_id"):
        return ""
    return summary(knowledge_text(settings, project_id, USER_PROFILE), message["user_id"])


def project_map(settings, project_id: str) -> tuple[str, str]:
    """(where the project map lives, its entries as compact lines): `knowledge/map.yaml`, or the repository's map
    for code delivery (ROUND5 D12). Text is '' when there is no map yet; an unreadable map is said so."""
    from assistant_kernel.core import projectmap
    _, path, shown = projectmap.location(settings, project_id)
    try:
        return shown, projectmap.render(projectmap.load(path))
    except (ValueError, OSError) as exc:
        return shown, f"(the map cannot be read: {exc}; fix it in the build stage in the format of assistant-task-continuity)"


BACKGROUND_TITLE = "archive"   # heading key (any language's heading is found, ROUND6)


def charter(settings, project_id: str) -> str:
    """Project definition. Dated archive material stays available by explicit lookup."""
    text = knowledge_text(settings, project_id, "charter.md")
    lines = text.splitlines()
    legacy = skill_rules.section_bounds(lines, BACKGROUND_TITLE)
    if legacy:
        text = "\n".join(lines[:legacy[0]] + lines[legacy[2]:]).strip()
    return text


CATALOG_LIMIT = 600   # characters per registration field; the directory is for routing, not for reading projects


def project_catalog(settings, projects: list[dict[str, Any]]) -> str:
    """Public routing directory: registered name, purpose and the charter's routing section (aliases, typical
    requests). It never reads business documents, background or profiles, and never creates a vault."""
    parts = []
    for row in projects:
        project_id, registered = row["project_id"], row.get("settings") or {}
        path = settings.data_root / "vaults" / project_id / "knowledge" / "charter.md"
        text = path.read_text("utf-8") if path.is_file() else ""
        purpose = registered.get("purpose") or skill_rules.section_text(text, "purpose") or "(not given)"
        lines = [f"### Project `{project_id}` · {registered.get('display_name') or project_id}"
                 + (" (Chief of Staff)" if row.get("kind") == "chief_of_staff" else ""),
                 f"**{i18n.heading('purpose')}**\n{purpose[:CATALOG_LIMIT]}"]
        routing = skill_rules.section_text(text, "routing")
        if routing:
            lines.append(f"**{i18n.heading('routing')}**\n{routing[:CATALOG_LIMIT]}")
        parts.append("\n\n".join(lines))
    return "\n\n".join(parts) or "(no other projects)"


async def project_catalog_for_run(kernel, settings, run: dict[str, Any]) -> str:
    """Routing projects get the public directory; Chief of Staff reads portfolio content only through Project Access."""
    if await kernel.project_kind(run["project_id"]) != "chief_of_staff":
        return await asyncio.to_thread(project_catalog, settings, await kernel.routing_projects(run["project_id"]))
    if not settings.project_access_enabled:
        return "(Project Access is disabled; no cross-project content was read. Portfolio coverage is unknown.)"
    public_catalog = await asyncio.to_thread(
        project_catalog, settings, await kernel.routing_projects(run["project_id"], include_kernel=True))
    from assistant_kernel.core.project_access import ProjectAccessService
    page = await ProjectAccessService(settings).portfolio_snapshot(
        run["project_id"], run_id=run["run_id"], claim_token=run["claim_token"])
    return ("Public routing directory (Kernel is the maintenance target):\n" + public_catalog +
            "\n\nAuthorized portfolio page (continue with read_portfolio_snapshot; missing coverage is unknown):\n"
            + json.dumps(page, ensure_ascii=False))


DOCUMENT_TITLES = {"task_contract": "Requirements document", "solution_design": "Design document",
                   "implementation_report": "Implementation report", "review_report": "Review report",
                   "improvement_proposal": "Improvement proposal", "working_notes": "PM working notes",
                   "domain_brief": "Industry brief (this task's research)", "operation_report": "Operation result"}


def document_sections(settings, task: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(kind, fingerprint, rendered text) for each current document; the fingerprint changes with the content."""
    sections = []
    for kind, title in DOCUMENT_TITLES.items():
        document = task["documents"].get(kind)
        if document:
            body = read_document(settings, task["project_id"], document)
            if document.get("spec_error"):
                body += f"\n\n> Kernel check: the creation parameters are wrong, the project cannot be created: {document['spec_error']}"
            elif document.get("spec"):
                body += "\n\n> Kernel check: the creation parameters are valid; creating the project can be proposed."
            if document.get("iteration_error"):
                body += ("\n\n> Kernel check: the iteration record is wrong (the release is not affected, but the record "
                         f"will be incomplete); please fix it: {document['iteration_error']}")
            elif document.get("iteration"):
                body += "\n\n> Kernel check: the iteration record is valid and is stored when the release is approved."
            if document.get("effect_review_error"):
                body += "\n\n> Kernel check: the effect review did not pass and needs fixing: " + document["effect_review_error"]
            if document.get("model_plan_error"):
                body += ("\n\n> Kernel check: the Model plan cannot be read and blocks build and release; please fix it: "
                         + document["model_plan_error"])
            elif document.get("model_plan"):
                body += (f"\n\n> Kernel check: the Model plan has {len(document['model_plan'])} row(s); whether their "
                         "vendors are configured is checked live (kernel_model_catalog).")
            sections.append((kind, document["sha256"], f"### {title} (sha {document['sha256'][:12]})\n\n{body}"))
    validation = task["documents"].get("validation")
    if validation:   # written by Kernel, it has no revision sha of its own
        text = f"### Kernel validation result\n\n{'passed' if validation.get('passed') else 'failed'}\n\n{validation.get('report') or ''}"
        sections.append(("validation", rules.validation_fingerprint(task), text))
    if task.get("kind", "delivery") == "delivery" and task.get("track") != "quick" and task.get("stage") in ("review", "release"):
        basis = rules.review_baseline(task)
        text = ("### Kernel review baseline (document revision SHAs, not content SHAs; bound by Kernel, never filled in "
                "by the model)\n\n")
        text += json.dumps(basis, ensure_ascii=False, sort_keys=True) if basis else "Input incomplete; the review cannot pass."
        text += "\nCurrent review state: " + (rules.review_error(task) or
                                               "baseline matches and the review passed; the release still needs the user's approval")
        bundle = rules.validated_bundle(task) or ""
        if bundle.startswith("git:"):
            text += (f"\nReview the Git commit {bundle[4:]}. Read that commit's content; when the working directory "
                     "differs, its check results do not stand in for it.")
        elif bundle.startswith("no-files:"):
            text += ("\nDelivery without files: check the actual results, delivery location and acceptance evidence the "
                     "current implementation report refers to.")
        elif bundle:
            text += (f"\nFixed delivery list: workspace://project/runtime/candidate-snapshots/{bundle}/bundle.json "
                     "(read it with read_authorized_file; files lists additions, changes and deletions with content SHAs. "
                     "The vault://<this project>/ prefix of artifact_uri corresponds to workspace://project/; read only "
                     "that snapshot and never re-seal the candidates.)")
        sections.append(("review_context", drafts.text_sha(text), text))
    return sections


def render_documents(settings, task: dict[str, Any]) -> str:
    return "\n\n".join(text for _, _, text in document_sections(settings, task)) or "(no documents in effect yet)"


def workspace_snapshot(settings, project_id: str, task_id: str, variant: str, *,
                       candidates: bool) -> tuple[str, str]:
    """Pin the authorized roots for one invocation; a build snapshot is also what the publisher checks against."""
    from assistant_kernel.services.workspace_scope import WorkspaceScopeService
    uri, sha = WorkspaceScopeService(settings).snapshot(
        project_id, task_id, None, candidate_enabled=candidates, variant=variant, shared_agreement=True)
    if candidates:
        plan = ProjectRuntimeManager(settings.data_root).ensure(project_id).vault_root / "runs" / task_id / \
            "resolved" / "execution-plan-build.json"
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text(json.dumps({"schema_version": "core-build-scope.v1", "bindings": {
            "workspace_scope_snapshot_uri": uri, "workspace_scope_snapshot_sha256": sha}}), "utf-8")
    return uri, sha


async def call_model(ctx, run: dict[str, Any], config: AgentConfig, prompt: str, *,
                     task_id: str | None, stage: str | None, session_id: str | None,
                     tools: frozenset[str], sandbox: str, candidates: bool = False,
                      subagents: int = 0, cwd: Path | None = None, images: tuple[dict, ...] = (),
                      stable_prefix: str | None = None, bounded_workspace: bool = False,
                      strict_job_tools: bool = False) -> AgentTurnResult:
    """One Codex invocation with the project's model settings and the scoped Kernel tools."""
    settings, harness = ctx.services["settings"], ctx.services["harness"]
    project_id = run["project_id"]
    fixed_rules = i18n.LANGUAGE_NOTE
    if await ctx.kernel.project_kind(project_id) == "chief_of_staff":
        fixed_rules += "\n\n" + prompt_text("chief-of-staff")
    if not session_id:
        header, separator, body = prompt.partition("\n\n")
        prompt = header + "\n\n" + fixed_rules + (separator + body if separator else "")
        if stable_prefix:
            prefix_header, prefix_separator, prefix_body = stable_prefix.partition("\n\n")
            stable_prefix = prefix_header + "\n\n" + fixed_rules + (prefix_separator + prefix_body if prefix_separator else "")
    from assistant_kernel.core import models
    route_version = config.route_version or models.version(models.load(settings))
    image_paths = ()
    if images:
        from assistant_kernel.core.images import validate_refs
        image_paths = await asyncio.to_thread(validate_refs, settings, project_id, images)
    invocation_id = f"{run['run_id']}-a{run['attempt']}-{uuid.uuid4().hex[:8]}"
    if settings.project_access_enabled:
        tools = tools | (PROJECT_ACCESS_TOOLS - {"request_project_access"} if bounded_workspace else PROJECT_ACCESS_TOOLS)
    if stage != "build":
        tools = tools - {"kernel_model_preflight"}
    if strict_job_tools:
        tools = tools.intersection(config.allowed_tools, OPERATION_READ_ONLY_TOOLS)
    allowed = effective_tools(tools, config.allowed_tools)
    prompt += (f"\n\n## Kernel runtime\nProject `{project_id}`, role `{config.agent_id}`, "
               f"run `{run['run_id']}`, task `{task_id or 'none'}`, stage `{stage or 'none'}`, "
               f"sandbox `{sandbox}`. Kernel manages scheduling, approvals, records and delivery. "
               f"Scoped Kernel tools: {', '.join(allowed) or 'none'}. Use map_lookup when available "
               "to locate project artifacts. Follow this turn's output contract.")
    if subagents:
        prompt += (" For every delegated assignment copy the project, task, stage, permitted actions, "
                   "evidence locations and expected result into the brief. The child returns findings "
                   "and blockers to the parent PM; delegated authority cannot exceed this turn's scope.")
    model, effort, window, compact = config.model, config.reasoning_effort, None, None
    if hasattr(harness, "resolve_model_profile"):
        profile = await harness.resolve_model_profile(
            project_id=project_id, provider=config.provider or settings.default_codex_provider,
            model=config.model or settings.default_codex_model, reasoning_effort=config.reasoning_effort,
            context_policy=config.context_policy,
            custom_context_window_tokens=config.model_context_window_tokens,
            custom_auto_compact_token_limit=config.model_auto_compact_token_limit)
        model, effort = profile.model, profile.reasoning_effort
        window, compact = profile.model_context_window_tokens, profile.model_auto_compact_token_limit
    scope_context: dict[str, str] = {}
    if allowed:
        owner = str(task_id or run["run_id"])
        scope_uri, scope_sha = workspace_snapshot(settings, project_id, owner, invocation_id, candidates=candidates)
        scope_context = {
            "ASSISTANT_DATA_ROOT": str(settings.data_root), "POSTGRES_DB": settings.postgres_database,
            "KERNEL_SCOPE_PROJECT_ID": project_id, "KERNEL_SCOPE_RUN_ID": str(run["run_id"]),
            "KERNEL_SCOPE_TASK_ID": owner, "KERNEL_SCOPE_CLAIM_TOKEN": str(run["claim_token"]),
            "KERNEL_SCOPE_WORKER_INSTANCE_ID": str(run["worker_id"]), "KERNEL_SCOPE_CORE": "1",
            "KERNEL_SCOPE_ALLOWED_TOOLS": ",".join(allowed), "KERNEL_SCOPE_STAGE": stage or "",
            "KERNEL_SCOPE_SNAPSHOT_URI": scope_uri, "KERNEL_SCOPE_SNAPSHOT_SHA256": scope_sha,
            "ASSISTANT_PROJECT_ACCESS_ENABLED": "1" if settings.project_access_enabled else "0",
            "KERNEL_SCOPE_EFFECTIVE_PERMISSIONS_JSON": "{}", "KERNEL_SCOPE_CONTEXT_VIEW_JSON": "{}",
        }
    from assistant_kernel.core.executors.auth_sync import sync
    await asyncio.to_thread(sync, settings, project_id, direction="in")

    async def share_refreshed_login() -> None:
        """A login Codex refreshes mid-turn invalidates every other copy: hand it on soon, not when the turn ends."""
        while True:
            await asyncio.sleep(AUTH_SYNC_SECONDS)
            try:
                await asyncio.to_thread(sync, settings, project_id, direction="out")
            except OSError:
                pass

    sharing = asyncio.create_task(share_refreshed_login())
    try:
        final_prompt = f"{prompt}\n\n{i18n.LANGUAGE_NOTE}"  # replies in the user's language (ROUND6)
        cache_meta = prompt_cache.from_prompt(
            final_prompt,
            stable_prefix=stable_prefix,
            provider=config.provider or settings.default_codex_provider,
            model=model,
            session_reused=bool(session_id),
        )
        result = await harness.run_turn(AgentTurnRequest(
            project_id=project_id, prompt=final_prompt,
            cwd=cwd or agent_home(settings, project_id, config.agent_id),
            physical_session_id=session_id, provider=config.provider, model=model, reasoning_effort=effort,
            context_policy=config.context_policy, model_context_window_tokens=window,
            model_auto_compact_token_limit=compact, sandbox=sandbox, timeout_seconds=config.timeout_seconds,
            invocation_id=invocation_id, cancel_event=ctx.cancel, scoped_tools=allowed, scope_context=scope_context,
            multi_agent_enabled=subagents > 0, max_concurrent_subagents=subagents, image_paths=image_paths,
            prompt_cache=cache_meta, disabled_skill_paths=getattr(config, "disabled_skill_paths", ()),
            selected_skill_paths=getattr(config, "selected_skill_paths", ()), bounded_workspace=bounded_workspace))
        from dataclasses import replace
        from assistant_kernel.core import models
        return replace(result, metadata={**result.metadata, "actual_route": {
            "profile": config.profile, "source": config.route_source, "provider": config.provider or settings.default_codex_provider,
            "model": model, "reasoning_effort": effort, "engine": "codex",
            "config_version": route_version}})
    finally:
        sharing.cancel()
        await asyncio.to_thread(sync, settings, project_id, direction="out")


async def call_for_json(ctx, run, config, prompt, *, missing_decision_hint=None, **kwargs) -> tuple[dict[str, Any] | None, AgentTurnResult]:
    """Call the model; if the final message is not a JSON object, ask once in the same session to fix it."""
    result = await call_model(ctx, run, config, prompt, **kwargs)
    parsed = parse_json_object(result.final_text)
    fix = None
    if parsed is None:
        fix = ("Your last message was not a valid JSON object. Follow the output requirements exactly: output only that "
               "JSON object and do no new work.")
    elif missing_decision_hint and parsed.keys() <= {'decision', 'message'} and parsed.get('decision') is None:
        fix = missing_decision_hint
    if fix and result.physical_session_id:
        first = result
        try:
            result = await call_model(ctx, run, config, fix,
                                      **{**kwargs, "session_id": result.physical_session_id, "images": (),
                                         "stable_prefix": None})
        except Exception as exc:
            prompt_cache.preserve_failed_repair(exc, first)
            raise
        result = prompt_cache.merge_results(first, result)
        parsed = parse_json_object(result.final_text)
    return parsed, result
