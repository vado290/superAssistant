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
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from assistant_kernel.core import gitdelivery, runtime, skills as skill_rules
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


def load_product_agent(settings, project_id: str, name: str, project_kind: str = "business", model_purpose: str | None = None) -> AgentConfig:
    loader = AgentLoader(settings)
    config, files = loader.load(project_id, f"project:{project_id}:{name}")
    vault = loader.runtime.ensure(project_id).vault_root
    capabilities = skill_rules.project_config(vault)["capabilities"]
    if project_kind == "chief_of_staff":
        capabilities = capabilities & {"project_management"}
    selection = skill_rules.select(vault, settings.data_root, role=name, purpose="job", capabilities=capabilities,
                                   project_kind=project_kind)
    from assistant_kernel.core import models   # model settings: config/models.yaml (0.46.1)
    if model_purpose:
        from assistant_kernel.core.model_gateway import resolve
        resolve(settings, project_id, model_purpose, "agent")
    config, _ = models.resolve(settings, name, config, project_id=project_id, purpose=model_purpose or "job")
    return AgentConfig(**{**config.__dict__, "skills_text": selection.render(vault), "skill_labels": tuple(selection.labels),
                          "config_sha256": skill_rules.digest(files + selection.files)})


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
            return {'outcome': outcome, **{k: value[k].strip() for k in keys}}
    raise JobFailed("product outcome lacks its report or handoff details")


async def run_agent(run: dict[str, Any], ctx, vault: Path, job: dict[str, Any], log: Path) -> dict[str, Any]:
    settings = ctx.services["settings"]
    name = job["entry"].split("/", 1)[1]
    config = await asyncio.to_thread(load_product_agent, settings, run["project_id"], name,
                                     await ctx.kernel.project_kind(run["project_id"]), job.get("model_purpose"))
    project_charter = await asyncio.to_thread(charter, settings, run["project_id"])
    planned = datetime.fromisoformat(run["input"]["planned_at"]).astimezone(ZoneInfo(job["timezone"]))
    stable_sections = [f"# Project {run['project_id']} · scheduled job {job['id']} (agent {name})",
                       "## Your role\n\n" + config.role_text,
                       *([config.skills_text] if config.skills_text else []),
                       '''## Output\n\nRead-only. Return exactly one JSON object. For a finished report use
{"outcome":"completed","summary":"the complete user-facing report"}. If missing facts or a decision prevent completion use
{"outcome":"needs_pm","question":"the specific decision needed","progress":"what you checked, intermediate references, and delivery status"}.
Write values in the user's language. Keep secrets out of questions and progress. The PM takes over blocked runs.''' ]
    stable = "\n\n".join(stable_sections)
    prompt = "\n\n".join([stable,
        *(["## Project charter\n\n" + project_charter] if project_charter else []),
        f"## This run's task (planned for {planned:%Y-%m-%d %H:%M}, {job['timezone']})\n\n{job['prompt']}"])
    result = await call_model(ctx, run, config, prompt, task_id=None, stage=None, session_id=None,
                              tools=READ_ONLY_TOOLS, sandbox="read-only", stable_prefix=stable)
    text = (result.final_text or "").strip()
    log.write_text(text, "utf-8")
    if not text:
        raise JobFailed("the agent gave no result")
    return {**parse_agent_result(text), "log": str(log.relative_to(vault)), "usage": result.usage.model_dump(),
            "model_metadata": result.metadata}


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
