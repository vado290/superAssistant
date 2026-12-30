"""Job executor (docs/ROUND3_PLAN.md section 6): runs one scheduled job of a project's runtime manifest.

- script: the project's script, in the vault, with a small environment (no Kernel secrets) and a hard timeout;
- agent: one model turn of a product agent (agents/<name>/: config.yaml, role.md, and skills whose load roles name
  it), read-only, with the job's prompt; its final message is the result (posted to a channel if the job says so);
- service_restart: restarts the project's own supervisord program.
A failure raises, so the Kernel retries up to the job's `retries` and then alerts the project's Supervisor channel.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from assistant_kernel.core import gitdelivery, role_memory, runtime, skills as skill_rules
from assistant_kernel.core.agents import AgentConfig, AgentLoader
from assistant_kernel.core.executors.common import READ_ONLY_TOOLS, call_model, charter
from assistant_kernel.storage import ProjectRuntimeManager

LOG_TAIL = 4000
PASSED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONIOENCODING", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
              "http_proxy", "https_proxy", "no_proxy")


class JobFailed(RuntimeError):
    pass


def _log_path(vault: Path, job_id: str, planned: str) -> Path:
    stamp = planned.replace(":", "").replace("-", "")[:15]
    path = vault / "runs" / "jobs" / job_id / f"{stamp}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


async def run_script(vault: Path, job: dict[str, Any], env_extra: dict[str, str], log: Path,
                     home: Path | None = None) -> dict[str, Any]:
    """Run in `home` (the repository for code delivery, else the vault); the log stays in the vault."""
    env = {key: os.environ[key] for key in PASSED_ENV if key in os.environ}
    env.update({"TZ": job["timezone"], **env_extra})
    started = time.monotonic()
    with log.open("wb") as out:
        process = await asyncio.create_subprocess_exec(
            *runtime.script_argv(job), cwd=str(home or vault), env=env, stdout=out, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
        try:
            code = await asyncio.wait_for(process.wait(), timeout=job["timeout_seconds"])
        except asyncio.TimeoutError:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # The session exited between wait cancellation and cleanup.
            await process.wait()
            raise JobFailed(f"stopped after the timeout ({job['timeout_seconds']} s); log {log.relative_to(vault)}")
        except asyncio.CancelledError:
            # Cancellation can come from lease loss. Stop the whole session before
            # letting the dispatcher report the run, so an orphan cannot keep writing.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # Preserve cancellation when the session has already exited.
            finally:
                await process.wait()
            raise
    tail = log.read_bytes()[-LOG_TAIL:].decode("utf-8", "replace").strip()
    if code != 0:
        raise JobFailed(f"exit code {code}; log {log.relative_to(vault)}; last output: {tail[-500:]}")
    return {"exit_code": 0, "seconds": round(time.monotonic() - started, 1), "log": str(log.relative_to(vault)),
            "summary": tail.splitlines()[-1][:300] if tail else "done"}


def load_product_agent(settings, project_id: str, name: str, project_kind: str = "business", model_purpose: str | None = None, *, withheld=()) -> AgentConfig:
    loader = AgentLoader(settings)
    config, files = loader.load(project_id, f"project:{project_id}:{name}")
    vault = loader.runtime.ensure(project_id).vault_root
    capabilities = skill_rules.project_config(vault)["capabilities"]
    if project_kind == "chief_of_staff":
        capabilities = capabilities & {"project_management"}
    from assistant_kernel.core.stage_roles import ROLES
    selection = skill_rules.select(vault, settings.data_root, role=name, stage=name if name in ROLES else None,
                                   purpose="job", capabilities=capabilities,
                                   project_kind=project_kind)
    if withheld:
        from dataclasses import replace
        selection = replace(selection, always=tuple(s for s in selection.always if s.label not in withheld),
                            on_demand=tuple(s for s in selection.on_demand if s.label not in withheld))
    from assistant_kernel.core import models   # model settings: config/models.yaml (0.46.1)
    if model_purpose:
        from assistant_kernel.core.model_gateway import resolve
        resolve(settings, project_id, model_purpose, "agent")
    config, _ = models.resolve(settings, name, config, project_id=project_id, purpose=model_purpose or "job")
    return AgentConfig(**{**config.__dict__, "skills_text": selection.render(vault), "skill_labels": tuple(selection.labels),
                          "config_sha256": skill_rules.digest([*files, *selection.files]),
                          "selected_skill_paths": tuple(str(p) for p in selection.files if p.name == 'SKILL.md'),
                          "disabled_skill_paths": tuple(str(s.path) for s in skill_rules.project_skills(vault)
                                                        if s.path not in selection.files)})


def parse_agent_result(text: str) -> dict[str, str]:
    """Require an explicit business outcome before publishing any model output."""
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise JobFailed("expected a structured product outcome") from exc
    if isinstance(value, dict):
        outcome = value.get('outcome')
        keys = ('summary',) if outcome == 'completed' else ('question', 'progress') if outcome == 'needs_pm' else ()
        if keys and all(isinstance(value.get(k), str) and value[k].strip() for k in keys):
            report = {'outcome': outcome, **{k: value[k].strip() for k in keys}}
            if outcome == "needs_pm" and value.get("handoff") in ("user", "internal") and "credential_request" not in value:
                report["handoff"] = value["handoff"]
            if outcome == 'needs_pm' and 'credential_request' in value:
                from assistant_kernel.core.credentials import KEY
                fields = value['credential_request']
                if (not isinstance(fields, dict) or set(fields) != {'key', 'service', 'purpose'} or
                    not all(isinstance(v, str) and 0 < len(v.strip()) <= 160 for v in fields.values()) or
                    not KEY.fullmatch(fields['key'])):
                    raise JobFailed('Invalid credential request metadata')
                report['credential_request'] = fields
            return report
    raise JobFailed("product outcome lacks its report or handoff details")


async def run_agent(run: dict[str, Any], ctx, vault: Path, job: dict[str, Any], log: Path) -> dict[str, Any]:
    settings = ctx.services["settings"]
    name = run['input'].get('staffed_role') or job['entry'].split('/', 1)[1]
    approved_sha = run['input'].get('legacy_role_sha')
    snapshot = None
    withheld = ()
    if approved_sha:
        from assistant_kernel.core.db import one
        async with ctx.kernel.db.tx() as c:
            row = await one(c, '''SELECT approved_runtime, appointment FROM core.pilot_roles WHERE project_id=%s
                AND role_id=%s AND active AND config_sha256=%s''', (run['project_id'], name, approved_sha))
        if not row:
            raise JobFailed('Scheduled role approval changed before execution')
        snapshot = row['approved_runtime']
        withheld = row['appointment'].get('pending_skills', ())
    if snapshot is not None:
        from assistant_kernel.core.role_versions import restore
        config = restore(snapshot)
    else:
        config = await asyncio.to_thread(load_product_agent, settings, run['project_id'], name,
                                         await ctx.kernel.project_kind(run['project_id']), job.get('model_purpose'),
                                         **({'withheld': withheld} if withheld else {}))
    if approved_sha and (config.agent_id != name or config.config_sha256 != approved_sha):
        raise JobFailed('Scheduled role configuration differs from the approved version')
    project_charter = await asyncio.to_thread(charter, settings, run["project_id"])
    planned = datetime.fromisoformat(run["input"]["planned_at"]).astimezone(ZoneInfo(job["timezone"]))
    stable_sections = [f"# Project {run['project_id']} · scheduled job {job['id']} (agent {name})",
                       "## Your role\n\n" + config.role_text,
                       *([config.skills_text] if config.skills_text else []),
                       '''## Output\n\nRead-only. Return exactly one JSON object. For a finished report use
{"outcome":"completed","summary":"the complete user-facing report"}. If missing facts or a decision prevent completion use
{"outcome":"needs_pm","question":"the specific decision needed","progress":"what you checked, intermediate references, and delivery status"}.
Write values in the user's language. Keep secrets out of questions and progress. For any missing technical result,
runtime, staff or service dependency include "handoff":"internal" and identify the producer and recovery condition.
Only a necessary choice or unique user input belongs in "handoff":"user". A technical handoff is recorded for
review. Do not ask users for run IDs or to relay reports. Do not claim that a report was delivered.''' ]
    stable = "\n\n".join(stable_sections)
    prompt = "\n\n".join([stable,
        *(["## Project charter\n\n" + project_charter] if project_charter else []),
        f"Kernel posts completed reports to `{job.get('post_result') or 'none'}`. "
        "Return blocked decisions through needs_pm for Kernel handoff.",
        f"## This run's task (planned for {planned:%Y-%m-%d %H:%M}, {job['timezone']})\n\n{job['prompt']}"])
    memory_sha, lessons = await role_memory.snapshot(ctx.kernel, run['project_id'], name)
    if lessons:
        prompt += '\n\n' + lessons
    result = await call_model(ctx, run, config, prompt, task_id=None, stage=None, session_id=None,
                              tools=READ_ONLY_TOOLS, sandbox="read-only", stable_prefix=stable,
                              strict_job_tools=config.strict_job_tools)
    text = (result.final_text or "").strip()
    if not text:
        raise JobFailed("the agent gave no result")
    report = parse_agent_result(text)
    log.write_text(json.dumps(report, ensure_ascii=False) if memory_sha else text, 'utf-8')
    return {**report, **role_memory.result_fields(memory_sha, text), "log": str(log.relative_to(vault)), "usage": result.usage.model_dump(),
            "model_metadata": result.metadata}


async def execute_pilot_turn(run: dict[str, Any], ctx) -> dict[str, Any]:
    """Synthetic pilot only. The caller supplies an isolated Linux worker and a public working copy."""
    from assistant_kernel.core import prompt_cache, design_checks
    from assistant_kernel.core.db import one
    from assistant_kernel.core.executors.common import load_agent
    from assistant_kernel.harness.base import AgentTurnRequest

    project = run['project_id']
    binding = run['pilot_binding']
    isolated = design_checks.isolated(run)
    root = ctx.services['pilot_public_root'].resolve(strict=True)
    role, work = ctx.kernel.pilot_assignment(run)
    async with ctx.kernel.db.tx() as c:
        row = await one(c, '''SELECT r.config_sha256,r.appointment,r.approved_runtime,r.logical_session,w.receipt,w.accepted_run FROM core.pilot_threads b
            JOIN core.pilot_roles r USING(project_id) LEFT JOIN core.pilot_role_work w
            ON w.project_id=r.project_id AND w.role_id=r.role_id AND w.work_id=%s
            AND (b.generation=1 OR EXISTS (SELECT 1 FROM core.runs a WHERE a.run_id=w.accepted_run
                AND a.result->'pilot_receipt'->>'generation'=b.generation::text))
            WHERE b.project_id=%s AND r.role_id=%s AND r.active AND NOT b.paused AND b.generation=%s
            AND b.holder=%s AND b.holder_token=%s''',
            (work, project, role, binding['generation'], run['run_id'], run['claim_token']))
    if not row:
        raise ValueError('Pilot assignment has no active registered role and claim')
    settings = ctx.services['settings']
    trial = run['run_type'] == 'role_turn' and run['purpose'] == 'skill_trial'
    withheld = row['appointment'].get('pending_skills', [])
    if row['approved_runtime'] is not None and not trial:
        from assistant_kernel.core.role_versions import restore
        config = restore(row['approved_runtime'])
    elif role == 'pm':
        config = await asyncio.to_thread(load_agent, settings, project, 'pm', native=False)
    elif withheld and not trial:
        config = await asyncio.to_thread(load_product_agent, settings, project, role, withheld=withheld)
    else:
        config = await asyncio.to_thread(load_product_agent, settings, project, role)
    approved_sha = run['input']['trial_sha'] if trial else row['config_sha256']
    if config.config_sha256 != approved_sha or config.agent_id != role:
        raise ValueError('Pilot role identity or approved configuration changed')
    if row['approved_runtime'] is None and not trial and row['appointment']:
        from assistant_kernel.core import personnel
        if role not in personnel.FIXED:
            runtime = await asyncio.to_thread(personnel.approved_snapshot, settings, project, role, row['appointment'])
            async with ctx.kernel.db.tx() as c:
                await c.execute('''UPDATE core.pilot_roles SET approved_runtime=%s WHERE project_id=%s AND role_id=%s
                    AND active AND config_sha256=%s AND approved_runtime IS NULL''', (runtime, project, role, approved_sha))
            from assistant_kernel.core.role_versions import restore
            config = restore(runtime.obj)
    # Pilot fixtures supply a manifest of shared brief text. Do not hydrate arbitrary vault references.
    assignment = run['input'].get('role_assignment')
    slot = run['input'].get('stage_assignment')
    image_paths = ()
    if slot:
        from assistant_kernel.core import stage_roles
        if slot != {'role_id': role, 'config_sha256': row['config_sha256'], 'generation': binding['generation']}:
            raise ValueError('Formal stage role changed before invocation')
        inp = run['input']
        # Only earlier accepted formal work on this task and thread generation is shared.
        async with ctx.kernel.db.tx() as c:
            prior = await (await c.execute('''SELECT w.role_id,w.receipt FROM core.pilot_role_work w
                JOIN core.runs r ON r.run_id=w.accepted_run WHERE w.project_id=%s AND w.work_id=%s
                AND r.input ? 'stage_assignment' AND r.input->'stage_assignment'->>'generation'=%s
                ORDER BY r.ended_at''', (project, work, str(binding['generation'])))).fetchall()
        originals = None
        if role == 'review':
            from assistant_kernel.services.candidate_bundle import CandidateBundleService
            service = CandidateBundleService(settings)
            digest = (inp.get('pilot_review_basis') or {}).get('bundle_sha')
            if digest and not digest.startswith(('git:', 'no-files:')):
                originals = await asyncio.to_thread(service.inspect, project, str(run['task_id']), digest)
                budget = 262144
                for entry in originals['files']:
                    if entry['operation'] == 'delete':
                        continue
                    if entry['size'] > budget:
                        entry['content_status'] = 'omitted: review budget exceeded; request narrower materials'
                        continue
                    artifact = await asyncio.to_thread(service.inspect, project, str(run['task_id']), digest,
                                                       entry['target_uri'], limit=budget)
                    entry['text'] = artifact['text']
                    budget -= len(artifact['text'].encode())
        stage_inputs = await ctx.kernel.stage_inputs(run)
        from assistant_kernel.core.images import select_images, validate_refs
        shared_images = [{**m, 'body': {k: m['body'][k] for k in ('text', 'images') if k in m['body']}}
                         for m in stage_inputs]
        images, image_note, _ = select_images(shared_images)
        image_paths = await asyncio.to_thread(validate_refs, settings, project, images) if images else ()
        corrections = [{"message_id": str(message["message_id"]),
                        "text": message["body"].get("text"),
                        "images": message["body"].get("images") or []}
                       for message in stage_inputs]
        draft_body = None
        if inp.get('draft_to_resume'):
            async with ctx.kernel.db.tx() as c:
                draft = await one(c, """SELECT result->>'draft_markdown' body FROM core.runs
                    WHERE project_id=%s AND task_id=%s AND run_id=%s AND status='succeeded'
                    AND input->'stage_assignment'->>'role_id'=%s
                    AND result->>'outcome'='needs_pm'""", (project, run['task_id'], inp['draft_to_resume'], role))
            draft_body = (draft or {}).get('body')
        brief = json.dumps({'instruction': inp.get('instruction'), 'note': inp.get('note'),
                            'task_goal': inp.get('task_goal'),
                            'unapproved_draft': draft_body,
                            **({'receipt_to_repair': inp['stage_receipt_error']} if 'stage_receipt_error' in inp else {}),
                            'corrections': corrections, 'basis': inp['stage_basis'], 'sealed_candidate': originals,
                            'questions': [{'id': q['id'], 'text': q['text']} for q in inp.get('questions') or []],
                            'answers': inp.get('answers'),
                            'supervisor_assumptions': inp.get('inferred_intent') or [],
                            'prior_stage_work': [dict(r) for r in prior],
                            'review_basis': inp.get('pilot_review_basis'),
                            'release_refs': (inp.get('release_item') or {}).get('content', {}).get('data')},
                           ensure_ascii=False) + image_note
    elif assignment:
        if (assignment['generation'] != binding['generation'] or assignment['config_sha256'] != config.config_sha256
                or run['input']['stage'] != 'build'):
            raise ValueError('Delegated execution inputs no longer match the approved assignment')
        from assistant_kernel.core import operations
        task = await ctx.kernel.get_task(run['task_id'])
        if not operations.authorized(task) or assignment['authority'] != task['documents']['operation_authority']:
            raise ValueError('Approved operation scope changed')
        if gitdelivery.config(settings, project):
            raise ValueError('Delegated text candidates require file delivery')
        brief = json.dumps({'approved_instruction': run['input']['instruction'],
                            'user_card_note': run['input'].get('note') or '',
                            'approved_files': assignment['files'],
                            'acceptance': assignment['authority']['scope'].get('verification')}, ensure_ascii=False)
    elif run['run_type'] == 'role_turn' and run['purpose'] == 'new_question':
        if (run['input']['generation'] != binding['generation'] or run['input']['config_sha256'] != config.config_sha256):
            raise ValueError('Selected specialist or shared scope changed')
        brief = run['input']['shared_question']
        if run.get('task_id') and role == 'pm':
            async with ctx.kernel.db.tx() as c:
                entries = await design_checks.handoff_index(c, project, run['task_id'])
            brief += design_checks.handoff_context(entries)
        if run['input'].get('stage_basis'):
            brief += '\nTask versions for this check:\n' + json.dumps(run['input']['stage_basis'])
    elif run['run_type'] == 'job' and ctx.services.get('team_project') == project:
        spec = run['input']['spec']
        brief = json.dumps({'scheduled_task': spec['prompt'], 'planned_at': run['input']['planned_at'],
                            'timezone': spec['timezone'], 'post_result': spec.get('post_result')}, ensure_ascii=False)
    elif trial:
        brief = run['input']['exercise'] + '\nReturn the requested answer in summary.'
    elif run['run_type'] == 'role_turn' and run['purpose'] == 'first_assignment':
        decision_id = run['input']['decision_id']
        async with ctx.kernel.db.tx() as c:
            approved = await one(c, '''SELECT proposal FROM core.personnel_decisions
                WHERE project_id=%s AND item_id=%s AND approved AND proposal->>'operation'='hire'
                AND proposal->>'role_id'=%s''', (project, decision_id, role))
        proposal = (approved or {}).get('proposal', {})
        if (work != 'appointment:' + decision_id or proposal.get('generation') != binding['generation']
                or (proposal.get('profile', {}).get('config_sha256') != config.config_sha256 and
                    row['appointment'].get('verified_appointment') != decision_id)):
            raise ValueError('First assignment does not match the approved appointment')
        brief = json.dumps({key: proposal[key] for key in ('first_task', 'acceptance')}, ensure_ascii=False)
    elif run['run_type'] == 'role_turn' and run['purpose'] == 'consult':
        if (row['config_sha256'] != run['input']['config_sha256'] or
                binding['generation'] != run['input']['generation'] or
                str(row['accepted_run']) != run['input']['accepted_run']):
            raise ValueError('The referenced role or work version changed before consultation')
        brief = ('Review the accepted work record above. Summarize its reporting basis, exceptions, '
                 'and limitations for the Supervisor. Use only the registered shared evidence.')
    else:
        brief = ctx.services['pilot_briefs'][str(run['run_id'])]
    if binding['generation'] > 1:
        generation_root = root / f"generation-{binding['generation']}"
        generation_root.mkdir(mode=0o700, exist_ok=True)
        if generation_root.resolve(strict=True) != generation_root:
            raise ValueError('Generation workspace identity changed')
        root = generation_root
        (root / role).mkdir(mode=0o700, exist_ok=True)
    if ctx.services.get('team_project') == project or run['purpose'] in ('first_assignment', 'skill_trial', 'new_question'):
        (root / role).mkdir(mode=0o700, exist_ok=True)
    cwd = (root / role).resolve(strict=True)
    if cwd.parent != root or not cwd.is_dir():
        raise ValueError('Pilot role needs a dedicated public workspace')
    writable = not assignment and not slot and role == 'build' and run['run_type'] == 'pm_turn' and run['input']['stage'] == 'build'
    sandbox = 'workspace-write' if writable else 'read-only'
    output = ('Return one JSON object. On completion use {"outcome":"completed","summary":"your nonempty report text"}. '
              'The summary must be a top-level string. If blocked use outcome needs_pm with question and progress. '
              'Use handoff="internal" for technical dependencies and handoff="user" only for a real owner decision.')
    if assignment:
        output += (' Submit a changes array with path, content (UTF-8 text), and expected_sha256 '
                   '(the confirmed baseline hash or null for a new file). Kernel stages only approved targets. '
                   'If the approved materials do not provide the baseline, return needs_pm.')
    reviewing = role == 'review' and run['run_type'] == 'pm_turn' and not assignment
    if slot:
        output = stage_roles.output_contract(role)
        if role in ('requirements', 'design', 'build'):
            output += (' When returning needs_pm, set handoff="internal" for staff coordination or evidence, '
                       'handoff="design_review" for independent review of an already submitted design, '
                       'or handoff="user" for a real user decision. Do not submit credentials in text. '
                       'Incomplete requirements or design markdown is retained as a draft only. '
                       'For a complete design awaiting its first review, return completed with the full markdown '
                       'and request an independent pre-build review in the summary.')
        if role == 'design':
            output += (' Only the Kernel can dispatch review. Never review your own work or claim user approval. '
                       'For MCP work compare official MCP tools, SDKs and existing read-only adapters first.')
    elif reviewing:
        basis = run['input'].get('pilot_review_basis')
        if not basis:
            raise ValueError('Pilot review needs a locked candidate and a matching validation record')
        brief += '\nKernel validation record: ' + json.dumps(basis)
        output = ('Return JSON with outcome completed, summary, and a review object. Cite bundle_sha and '
                  'validation_sha from the locked record. State the evidence and any conflict with the '
                  'implementation claim in finding. Set verdict to pass or rework; for rework set return_to to build.')
    if isolated:
        # Use the exact brief authorized for this review, not the author's team history.
        # No sealed candidate exists at design time.
        pending = run['input']['design_check']
        materials = ('the two authorized revisions and bound excerpts' if pending.get('scope')
                     else 'only the supplied approved excerpts')
        output = (
            'Independent PRE-BUILD design review only. No code candidate or release approval. '
            f'Review {materials} against the requested checks. Cite evidence and '
            'counterexamples. Check whether the plan can be executed. Never demand a result due only after '
            'build or your own session isolation proof. Missing prerequisites due now must block. Return JSON '
            '{"outcome":"completed","summary":"...","design_review":{"requirements_sha":"<task_contract SHA>",'
            '"design_sha":"<solution_design SHA>","verdict":"pass|rework|blocked","finding":"...",'
            '"evidence":"precise checks and evidence references"}}. Echo both exact version digests.')
        row["receipt"] = None
        if pending.get('scope'):
            try:
                review_task = await ctx.kernel.get_task(run['task_id'])
                material = design_checks.review_material(settings, review_task, pending)
                packet = design_checks.packet_summary(pending, material)
            except (KeyError, TypeError, ValueError, OSError):
                return {"review_not_started": "materials_or_scope_changed"}
            brief += ("\nKernel-verified role, author run references and authorized file hashes: "
                      + json.dumps(packet) + "\nInspect both full files in the isolated current directory. "
                      "The Kernel verifies the fresh physical session after you return. Never request raw session IDs.")
            output += (' Also return a separate top-level feasibility object with verdict and items. '
                       'Each item needs id, verdict, environment, evidence, counterexample, pass_if, fail_if, action. '
                       'Fields are nonempty strings (at most 1500 characters each). Assess testability, not live execution. '
                       'Use pass, rework or blocked; blocked dominates rework, which dominates pass. '
                       'Cover each of these approved IDs exactly once: ' + json.dumps(pending['scope']['checks']))
    if not isolated and row['receipt'] is None:
        async with ctx.kernel.db.tx() as c:
            inherited = await one(c, '''SELECT w.receipt FROM core.role_transfers x JOIN core.pilot_role_work w
                ON (w.project_id,w.role_id,w.work_id,w.accepted_run)=(x.project_id,x.original_role,x.work_id,x.original_run)
                JOIN core.personnel_decisions d ON d.item_id=x.decision_id WHERE x.project_id=%s AND x.successor=%s
                AND x.work_id=%s AND NOT (d.proposal ? 'next_generation') AND d.proposal->>'generation'=%s
                AND (%s=1 OR EXISTS (SELECT 1 FROM core.runs a WHERE a.run_id=w.accepted_run
                    AND a.result->'pilot_receipt'->>'generation'=%s)) ORDER BY d.decided_at DESC LIMIT 1''',
                (project,role,work,str(binding['generation']),binding['generation'],str(binding['generation'])))
            if not inherited and binding['generation'] > 1:
                inherited = await one(c, '''SELECT jsonb_build_object('summary',m->'summary') AS receipt
                    FROM core.role_transfers x JOIN core.personnel_decisions d ON d.item_id=x.decision_id
                    CROSS JOIN LATERAL jsonb_array_elements(d.proposal->'materials') m
                    WHERE x.project_id=%s AND x.successor=%s AND x.work_id=%s AND d.approved
                    AND d.proposal->>'next_generation'=%s AND m->>'work_id'=x.work_id
                    AND m->>'source_run'=x.original_run::text''',(project,role,work,str(binding['generation'])))
            if inherited:
                row['receipt'] = inherited['receipt']
    from assistant_kernel.core.role_versions import skill_reference_packet
    paths = config.selected_skill_paths
    if role in ('design', 'build'):
        # Keep MCP-specific material out of unrelated bounded stage prompts.
        import re
        scope = ' '.join(str(run['input'].get(key) or '') for key in ('task_goal', 'instruction', 'note'))
        if not re.search(r'\bMCP\b|Model Context Protocol|assistant-mcp-design', scope, re.I | re.ASCII):
            paths = tuple(path for path in paths if Path(path).parent.name != 'assistant-mcp-design')
    resources = await asyncio.to_thread(skill_reference_packet, paths)
    if resources:
        brief += '\nApproved skill resources: ' + json.dumps(resources, ensure_ascii=False)
    memory_sha, lessons = await role_memory.snapshot(ctx.kernel, project, role) if not (trial or isolated) else ('', '')
    if lessons:
        brief += '\n\n' + lessons
    parts = prompt_cache.pilot_prompt(background=binding['public_background'], role_id=role,
        role_text='\n\n'.join(filter(None, [config.role_text, config.skills_text])), authority=sandbox,
        work_id=work, accepted_state=json.dumps(row['receipt'], ensure_ascii=False), instruction=brief,
        output=output)
    # Only public role identifiers belong in the shared execution history.
    from dataclasses import replace
    from assistant_kernel.core.db import all_rows
    async with ctx.kernel.db.tx() as c:
        colleagues = await all_rows(c, 'SELECT role_id FROM core.pilot_roles WHERE project_id=%s AND active ORDER BY role_id', (project,))
    parts = replace(parts, dynamic_context=parts.dynamic_context+'\nCurrent colleagues: '+', '.join(r['role_id'] for r in colleagues))
    native = None if isolated else binding['native_id']
    probe = getattr(ctx.services['pilot_harness'], 'session_available', None)
    rotate = bool(native and (memory_sha or slot and role == 'review' or probe and not await asyncio.to_thread(probe, project, native)))
    if rotate:
        async with ctx.kernel.db.tx() as c:
            cleared = await one(c, '''UPDATE core.pilot_threads SET native_id=NULL WHERE project_id=%s AND holder=%s
                AND holder_token=%s AND generation=%s AND native_id=%s AND NOT paused RETURNING generation''',
                (project, run['run_id'], run['claim_token'], binding['generation'], native))
        if not cleared:
            raise ValueError('Thread binding changed before rotation')
        native = None
    request = AgentTurnRequest(project_id=project, prompt=parts.render(), cwd=cwd, physical_session_id=native,
        image_paths=image_paths,
        model=config.model, provider=config.provider, timeout_seconds=config.timeout_seconds,
        sandbox=sandbox, bounded_workspace=True, generation_workspace_only=isolated or bool(memory_sha) or binding['generation'] > 1 or bool(slot and role == 'review'),
        reasoning_effort=config.reasoning_effort, model_context_window_tokens=config.model_context_window_tokens,
        model_auto_compact_token_limit=config.model_auto_compact_token_limit, cancel_event=ctx.cancel,
        selected_skill_paths=config.selected_skill_paths, disabled_skill_paths=config.disabled_skill_paths,
        prompt_cache=prompt_cache.from_prompt(parts.render(), parts.stable_prefix, provider=config.provider,
                                               model=config.model, session_reused=bool(native)))
    reader = None
    if native and sandbox == 'read-only' and (run['purpose'] in ('consult', 'new_question') or run['run_type'] == 'job'):
        async def reader_started(pid, ticks):
            nonlocal reader
            reader = (pid, ticks)
        request = replace(request, process_started_callback=reader_started)
    if writable:
        from dataclasses import replace
        from assistant_kernel.core import writer_handoff
        if await writer_handoff.register(ctx.kernel, run, cwd):
            async def started(pid, ticks):
                ctx.writer_pid = pid
                await writer_handoff.bind_process(ctx.kernel, run, pid, ticks)
            request = replace(request, process_started_callback=started)
    trusted = {}
    harness = ctx.services['pilot_harness']
    if isolated and pending.get("scope"):
        # The model can neither supply the preflight nor choose arbitrary material paths.
        with tempfile.TemporaryDirectory(prefix="kernel-review-") as directory:
            folder = Path(directory)
            for name, data in material.items():
                (folder / name).write_bytes(data)
            preflight = getattr(harness, "preflight_review", None)
            if not preflight:
                return {"review_not_started": "preflight_unavailable"}
            try:
                proof = await asyncio.to_thread(preflight, folder, packet["body_sha256"])
                if (not isinstance(proof, dict) or proof.get("read_only") is not True or not proof.get("version")
                        or proof.get("sha256") != packet["body_sha256"]):
                    return {"review_not_started": "preflight_unverified"}
                if design_checks.scope(settings, review_task, config.config_sha256) != pending['scope']:
                    return {"review_not_started": "scope_revoked"}
            except (ValueError, OSError):
                return {"review_not_started": "sandbox_or_material_unavailable"}
            trusted = {"review_preflight": proof, "review_packet": packet}
            result = await harness.run_turn(replace(request, cwd=folder))
    else:
        result = await harness.run_turn(request)
    if not result.physical_session_id or (native and result.physical_session_id != native):
        raise ValueError('Pilot harness could not verify the active thread')
    try:
        outcome = parse_agent_result(result.final_text)
    except JobFailed:
        if reader and reader[1] is not None:
            from assistant_kernel.core.writer_handoff import group_gone
            if group_gone(reader[0]):
                ctx.readonly_exit = dict(pgid=reader[0], start_ticks=reader[1], native_id=native,
                                         generation=binding['generation'], config_sha256=config.config_sha256)
        raise
    if isolated and outcome['outcome'] == 'completed':
        payload = json.loads(result.final_text)
        outcome['design_review'] = payload.get('design_review')
        if pending.get("scope"):
            outcome['feasibility'] = payload.get('feasibility')
    if slot and outcome['outcome'] == 'needs_pm' and not outcome.get('credential_request'):
        payload = json.loads(result.final_text)
        if payload.get('handoff') in ('internal', 'design_review') and role in ('requirements','design','build'):
            outcome['handoff'] = payload['handoff']
        if role in ('requirements', 'design') and isinstance(payload.get('markdown'), str) and payload['markdown'].strip():
            outcome['draft_markdown'] = payload['markdown']
    if slot and outcome['outcome'] == 'completed':
        payload = json.loads(result.final_text)
        if (role == 'review' and originals and any(f.get('content_status') for f in originals['files'])
                and isinstance(payload.get('review'), dict) and payload['review'].get('verdict') == 'pass'):
            return_work = {'outcome': 'needs_pm', 'handoff': 'internal',
                           'question': 'Provide reviewable access to the omitted files.',
                           'progress': 'Sealed review materials exceeded the review budget.'}
            payload = {}
            outcome = return_work
        keys = {'build': ('markdown', 'changes'), 'review': ('review',),
                'release': ('bundle_sha', 'review_sha', 'validation_sha')}.get(role, ('markdown',))
        outcome.update({key: payload[key] for key in keys if key in payload})
    elif reviewing and not slot:
        outcome['review'] = json.loads(result.final_text).get('review')
    if assignment and outcome['outcome'] == 'completed':
        outcome['changes'] = json.loads(result.final_text).get('changes')
    if not assignment and not slot and run['run_type'] == 'pm_turn' and outcome['outcome'] != 'completed':
        raise ValueError('Pilot PM turn needs an explicit completed receipt')
    return {**outcome, **trusted, **role_memory.result_fields(memory_sha, result.final_text),
            'skill_resources': [resource['resource'] for resource in resources],
            'session_id': result.physical_session_id, 'config_sha256': config.config_sha256,
            'model_metadata': result.metadata, 'pilot_receipt': {'generation': binding['generation'],
            'native_id': result.physical_session_id, 'config_sha256': config.config_sha256, 'work': outcome}}


async def execute_job(run: dict[str, Any], ctx) -> dict[str, Any]:
    settings = ctx.services["settings"]
    project_id, job = run["project_id"], run["input"]["spec"]
    vault = ProjectRuntimeManager(settings.data_root).ensure(project_id).vault_root
    planned = run["input"]["planned_at"]
    log = _log_path(vault, job["id"], planned)
    if job["type"] == "script":
        env = {"PROJECT_ID": project_id, "JOB_ID": job["id"], "PLANNED_AT": planned, "RUN_ID": str(run["run_id"]),
               "MANUAL_RUN": "1" if run["input"].get("manual") else "0",
               "STARTED_AT": datetime.now(timezone.utc).isoformat()}
        code = gitdelivery.config(settings, project_id)   # code delivery: scripts live in the repository
        home = await asyncio.to_thread(gitdelivery.runtime_home, code) if code else None
        return await run_script(vault, job, env, log, home)
    if job["type"] == "agent":
        return await run_agent(run, ctx, vault, job, log)
    output = await asyncio.to_thread(runtime.CONTROL.restart, project_id, job["entry"])
    log.write_text(output, "utf-8")
    if "ERROR" in output.upper() and "STARTED" not in output.upper():
        raise JobFailed(f"restarting service {job['entry']} failed: {output[-300:]}")
    return {"summary": f"service {job['entry']} restarted", "log": str(log.relative_to(vault))}
