"""Task state machine (plan section 3): the only code that changes task state.

Every function here runs inside the caller's transaction, after the project row
has been locked. Each transition updates the task and creates exactly one new
cursor: a queued run or a card item (principle P7).
"""
from __future__ import annotations

import asyncio
from typing import Any

from psycopg.types.json import Jsonb

from assistant_kernel.core import cards, drafts, i18n, iterlog, rules, operations
from assistant_kernel.core.i18n import t
from assistant_kernel.core.db import all_rows, event, one
from assistant_kernel.core.skills import SHARED_FILES

MUTEX = {"pm_turn": "pm", "supervisor": "supervisor", "validation": "validation", "publish": "publish",
         "bootstrap": "bootstrap", "triage": "triage"}
JSON_FIELDS = ("documents", "approvals", "pm_session")

DECISION_ACTIONS = {
    'personnel': ('approve', 'reject'),
    "release": ("approve", "reject"),
    "complete": ("approve", "reject"),
    "cancel": ("approve", "reject"),
    "new_task": ("approve", "reject"),
    "run_failed": ("retry", "stop"),
    "reconcile": ("published", "failed"),
    "create_project": ("approve", "reject"),
    "project_task": ("approve", "reject"),
    "grant": ("approve", "reject"),
    "project_access_request": ("approve", "reject"),
    "followups": ("approve", "reject"),
    "shared_update": ("approve", "reject"),
    "model_change": ("approve", "reject"),
    "handoff": ("approve", "reject"),
}
MAX_SHARED_UPDATE = 4000
MAX_FOLLOWUPS = 5
SESSION_TURNS = 8          # PM turns one native session may run before a fresh one takes over from the ledger
EVOLUTION_INSTRUCTION = ("Review this project on demand: use the requested observation window and the project's "
                         "current files, find what is most worth improving and submit an improvement_proposal document.")



class InvalidResult(ValueError):
    """A model result breaks the contract; the run is failed (and retried) instead of applied."""


class InvalidStageReceipt(InvalidResult):
    """A formal stage worker submitted a receipt that the same role must repair."""

    def __init__(self, role: str, message: str):
        super().__init__(message)
        self.role = role


# ---------------------------------------------------------------- basic writes

async def load_task(c, task_id) -> dict[str, Any] | None:
    return await one(c, "SELECT * FROM core.tasks WHERE task_id=%s FOR UPDATE", (task_id,))


async def _update(c, task: dict[str, Any], **fields: Any) -> dict[str, Any]:
    names = list(fields)
    values = [Jsonb(fields[n]) if n in JSON_FIELDS else fields[n] for n in names]
    sets = ", ".join(f"{n}=%s" for n in names)
    row = await one(c, f"""UPDATE core.tasks SET {sets}, state_revision=state_revision+1, updated_at=now()
                           WHERE task_id=%s RETURNING *""", (*values, task["task_id"]))
    if "state" in fields and fields["state"] != task["state"]:
        await event(c, task["project_id"], "task_state", task_id=task["task_id"],
                    old=task["state"], new=fields["state"], stage=row["stage"])
    return row


async def enqueue(c, project_id: str, run_type: str, purpose: str = "default", run_input: dict | None = None,
                  *, task: dict[str, Any] | None = None, base: dict | None = None) -> dict[str, Any]:
    base = base if base is not None else ({"state_revision": task["state_revision"]} if task else {})
    return await one(
        c, """INSERT INTO core.runs(project_id, task_id, run_type, purpose, input, base, mutex_key)
              VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *""",
        (project_id, task["task_id"] if task else None, run_type, purpose, Jsonb(run_input or {}),
         Jsonb(base), f"{MUTEX[run_type]}:{project_id}" if run_type in MUTEX else None))


async def enqueue_job(c, job: dict[str, Any], planned, *, manual: bool, mutex_key: str,
                      request_key: str | None = None) -> dict[str, Any]:
    """A run of a scheduled job (ROUND3 S3): no task; one at a time per job; retried `retries` times."""
    staffing = {}
    if job['spec'].get('type') == 'agent':
        binding = await one(c, 'SELECT dispatch_mode, paused FROM core.pilot_threads WHERE project_id=%s',
                            (job['project_id'],))
        if binding and binding['dispatch_mode'] == 'draining':
            return {'refused': 'team_offline'}
        role = job['spec']['entry'].removeprefix('agents/')
        retired = await one(c, 'SELECT 1 FROM core.pilot_roles WHERE project_id=%s AND role_id=%s AND NOT active', (job['project_id'],role))
        if retired:
            transfer = await one(c, '''SELECT t.successor FROM core.role_job_transfers t JOIN core.pilot_roles r
                ON r.project_id=t.project_id AND r.role_id=t.successor AND r.active WHERE t.project_id=%s AND t.job_id=%s
                AND t.approved_spec=%s''',(job['project_id'],job['job_id'],Jsonb(job['spec'])))
            if not transfer:
                return {'refused':'retired_role'}
            staffing['staffed_role'] = transfer['successor']
        if binding and binding['dispatch_mode'] == 'legacy':
            approved = await one(c, '''SELECT config_sha256 FROM core.pilot_roles
                WHERE project_id=%s AND role_id=%s AND active''', (job['project_id'], staffing.get('staffed_role', role)))
            if not approved or binding['paused']:
                return {'refused': 'role_unavailable'}
            staffing['legacy_role_sha'] = approved['config_sha256']
    return await one(
        c, """INSERT INTO core.runs(project_id, run_type, purpose, input, mutex_key, max_attempts)
              VALUES (%s, 'job', 'default', %s, %s, %s) RETURNING *""",
        (job["project_id"], Jsonb({"job_id": job["job_id"], "kind": job["kind"], "spec": job["spec"],
                                   "planned_at": planned.isoformat(), "manual": manual, **staffing,
                                   **({"request_key": request_key} if request_key else {})}),
         mutex_key, int(job["spec"].get("retries", 1)) + 1))


async def cancel_job_runs(c, project_id: str, job_id: str, reason: str, *, keep_spec: dict | None = None) -> None:
    """Withdraw a job's queued runs: the job was paused or retired, or (keep_spec) they were queued under a spec that
    is no longer current. Running runs are left alone; their result is recorded as stale (_job_superseded)."""
    keep = Jsonb(keep_spec) if keep_spec is not None else None
    rows = await all_rows(c, """UPDATE core.runs SET status='cancelled', ended_at=now()
        WHERE project_id=%s AND run_type='job' AND status='queued' AND input->>'job_id'=%s
          AND (%s::jsonb IS NULL OR input->'spec' IS DISTINCT FROM %s::jsonb) RETURNING run_id""",
                          (project_id, job_id, keep, keep))
    for row in rows:
        await event(c, project_id, "job_run_cancelled", run_id=row["run_id"], job_id=job_id, reason=reason)


async def notify(c, project_id: str, role: str, text: str, *, task_id=None, chat: dict | None = None,
                 **body: Any):
    """Queue an outbound message for the gateway; extra body fields (e.g. link_message) travel with it."""
    chat = chat or {}
    row = await one(
        c, """INSERT INTO core.messages(project_id, channel, chat_id, user_id, direction, role, body, task_id,
                                        delivery_status)
              VALUES (%s, %s, %s, %s, 'outbound', %s, %s, %s, 'pending') RETURNING message_id""",
        (project_id, chat.get("channel", "kernel"), chat.get("chat_id"), chat.get("user_id"), role,
         Jsonb({"text": text, **body}), task_id))
    return row["message_id"]


# ---------------------------------------------------------------- transitions (each creates one cursor)

async def to_supervising(c, task, reason: str, **data: Any) -> dict[str, Any]:
    task = await _update(c, task, state="supervising")
    await enqueue(c, task["project_id"], "supervisor", "evaluate", {"reason": reason, **data}, task=task)
    return task


async def to_pm(c, task, turn_input: dict[str, Any], *, stage: str | None = None) -> dict[str, Any]:
    stage = stage or task["stage"]
    from assistant_kernel.core import stage_roles
    if not turn_input.get('role_assignment') and not operations.active(task):
        slot = await stage_roles.assignment(c, task, stage)
        if slot:
            turn_input = {**turn_input, 'stage_assignment': slot, 'stage_basis': stage_roles.basis(task)}
    session = task["pm_session"]
    # A new session on a stage change or after SESSION_TURNS turns; it resumes from the ledger, notes and documents.
    fresh = session.get("stage") != stage or (session.get("turns") or 1) >= SESSION_TURNS
    if operations.active(task) and stage == "build":
        docs = {key: value for key, value in task["documents"].items() if key not in ("validation", "implementation_report")}
        task = await _update(c, task, documents=docs)
    task = await _update(c, task, state="pm", stage=stage)
    await enqueue(c, task["project_id"], "pm_turn", "default",
                  {**turn_input, "stage": stage, "fresh_session": fresh}, task=task)
    return task


async def to_awaiting(c, task, item: dict[str, Any]) -> dict[str, Any]:
    task = await _update(c, task, state="awaiting_user")
    await cards.replace_task_item(c, task["project_id"], task["task_id"], item)
    return task


async def to_validating(c, task) -> dict[str, Any]:
    task = await _update(c, task, state="validating")
    bundle = (task["documents"].get("implementation_report") or {}).get("bundle_sha")
    await enqueue(c, task["project_id"], "validation", "default",
                  {"bundle_sha": bundle, **({"operation_authority": task["documents"].get("operation_authority")}
                                           if operations.active(task) else {})}, task=task)
    return task


async def to_publishing(c, task) -> dict[str, Any]:
    task = await _update(c, task, state="publishing", stage="release")
    release = task["approvals"]["release"]
    review = task["documents"].get("review_report") or {}
    await enqueue(c, task["project_id"], "publish", "default",
                  {"bundle_sha": release["bundle_sha"], "approval_message_id": release.get("message_id"),
                   "review_run_id": review.get("run_id") if release.get("review_sha") else None}, task=task)
    return task


async def to_bootstrapping(c, task, spec: dict[str, Any]) -> dict[str, Any]:
    # A failed attempt retains its reservation. Retry must restore pending before completion can activate it.
    await c.execute("""UPDATE core.project_lifecycle SET lifecycle_state='pending', updated_at=now()
        WHERE project_id=%s AND lifecycle_state='failed'
          AND metadata->>'source_task_id'=%s""", (spec["project_id"], str(task["task_id"])))
    task = await _update(c, task, state="bootstrapping")
    await enqueue(c, task["project_id"], "bootstrap", "default", {"spec": spec}, task=task)
    return task


RELEASED = ("published", "published_after_reconcile")   # close reasons where the approved release took effect


async def close(c, task, state: str, reason: str, published_files: list[str] | None = None,
                commits: list[dict] | None = None) -> dict[str, Any]:
    """Finish a task, withdraw its runs and card item, then start the next queued task."""
    task = await _update(c, task, state=state, close_reason=reason, closed_at=_now())
    await c.execute("UPDATE core.runs SET status='cancelled', ended_at=now() WHERE task_id=%s AND status='queued'",
                    (task["task_id"],))
    await c.execute("UPDATE core.runs SET cancel_requested=true WHERE task_id=%s AND status IN ('running','reconciling')",
                    (task["task_id"],))
    await cards.remove_items(c, task["project_id"], lambda i: i["target"] != {"kind": "task", "id": str(task["task_id"])})
    await cards.clear_task_extras(c, task["project_id"], task["task_id"])
    files = ", ".join(f.split("/", 3)[-1] for f in published_files or [])
    pid = task["project_id"]
    origin_chat = None
    if task.get('source_message_id') and task['origin'] in ('user', 'supervisor'):
        origin_chat = await one(c, """SELECT channel, chat_id, user_id FROM core.messages
            WHERE project_id=%s AND message_id=%s AND direction='inbound'""",
            (pid, task['source_message_id']))
    receipt = await notify(c, pid, "pm",
                 (t("mx.task_completed", goal=task["goal"][:100])
                  + ("\n" + t("mx.published_files", files=files) if files else ""))
                 if state == "completed" else t("mx.task_stopped", goal=task["goal"][:100]),
                 task_id=task["task_id"], chat=origin_chat)
    if str(task.get('source_ref') or '').startswith('product-run:'):
        resolution = {'state': state, 'reason': reason, 'files': published_files or [],
                      'report': task['documents'].get('operation_report') or task['documents'].get('implementation_report'),
                      'close_message_id': str(receipt)}
        rid = task['source_ref'].split(':', 1)[1]
        source = await one(c, """SELECT input FROM core.runs WHERE run_id=%s AND project_id=%s
            AND result->>'pm_task_id'=%s AND status='handed_off'""", (rid, pid, str(task['task_id'])))
        post = source['input']['spec'].get('post_result') if source else None
        if state == 'completed' and post in ('pm', 'supervisor'):
            report = resolution['report'] or {}
            text = '\n'.join(filter(None, [source['input']['job_id'], source['input']['planned_at'],
                                            report.get('ref'), *resolution['files']]))
            summary = await one(c, """SELECT result->>'summary' AS text FROM core.runs WHERE task_id=%s
                AND run_type='pm_turn' AND status='succeeded' ORDER BY ended_at DESC NULLS LAST LIMIT 1""", (task['task_id'],))
            if summary and summary['text']:
                text += '\n' + summary['text']
            delivery = await notify(c, pid, post, text, task_id=task['task_id'], product_result_run=rid)
            resolution['delivery_message_id'] = str(delivery)
        await c.execute("""UPDATE core.runs SET result=result || jsonb_build_object('resolution', %s::jsonb, 'handoff_state', 'closed'::text)
                           WHERE project_id=%s AND run_id=%s AND status='handed_off'
                             AND result->>'pm_task_id'=%s""",
                        (Jsonb(resolution), pid, task['source_ref'].split(':', 1)[1], str(task['task_id'])))
    if state == "completed":   # PM-channel input no agent has seen (it came during validating, publishing, ...)
        seen = await one(c, """SELECT max(started_at) AS at FROM core.runs WHERE task_id=%s
                               AND run_type='supervisor' AND status='succeeded'""", (task["task_id"],))
        unread = [m for m in await pending_inputs(c, task["task_id"])   # Supervisor reads the recent conversation
                  if m["role"] == "pm" and m["message_id"] != task.get("source_message_id") and m["body"].get("text")
                  and (seen["at"] is None or m["created_at"] > seen["at"])]
        if unread:
            await notify(c, pid, "pm", t("mx.unread_intro") + "\n"
                         + "\n".join(f"- {m['body']['text'][:200]}" for m in unread[:5])
                         + "\n" + t("mx.unread_outro"), task_id=task["task_id"])
    if state == "completed" and rules.approval_valid(task, "release"):
        docs = task["documents"]
        await c.execute(
            "UPDATE core.projects SET operational_baseline=%s, updated_at=now() WHERE project_id=%s",
            (Jsonb({"task_id": str(task["task_id"]), "task_contract": docs.get("task_contract"),
                    "solution_design": docs.get("solution_design"),
                    "bundle_sha": task["approvals"]["release"]["bundle_sha"]}), task["project_id"]))
    await record_task(c, task, state, reason, published_files, commits)
    await activate_next(c, task["project_id"])
    return task


# ---------------------------------------------------------------- the change stream (ROUND4_PLAN section 2)

async def insert_iteration(c, project_id: str, task_id, *, kind: str, title: str, reason: str, source: str = "user",
                           source_ref: str | None = None, changes: list | None = None, significance: str = "minor",
                           facts: dict | None = None, outcome: str = "", complete: bool = True,
                           created_at: str | None = None, **texts: str) -> dict[str, Any] | None:
    """One row of the project's change stream; a task gets at most one row of each kind. `created_at` dates a row
    imported from history (a commit's time) instead of now."""
    changes = changes or []
    files = list((facts or {}).get("files") or [])
    row = {"title": title[:200], "reason": reason, "changes": changes,
           "artifacts": iterlog.artifacts(changes, files),
           "significance": "major" if significance == "major" or iterlog.auto_major(files) else "minor"}
    return await one(
        c, """INSERT INTO core.iterations(project_id, task_id, kind, title, source, source_ref, reason, changes,
                                          artifacts, significance, verification, expected_effect, measure, followups,
                                          outcome, facts, complete, search_text, created_at)
              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      COALESCE(%s::timestamptz, now()))
              ON CONFLICT (task_id, kind) WHERE task_id IS NOT NULL DO NOTHING RETURNING *""",
        (project_id, task_id, kind, row["title"], source, source_ref, reason, Jsonb(changes), row["artifacts"],
         row["significance"], *(texts.get(k, "") for k in ("verification", "expected_effect", "measure", "followups")),
         outcome, Jsonb(facts or {}), complete, iterlog.search_text(row), created_at))


async def grant_directory(c, project_id: str, directory: dict[str, str], *, reason: str, source: str = "user",
                          approval_message_id=None) -> None:
    """Give a project a checked directory (grants.check_directory) from its next run on; replaces a grant of the same
    directory, keeping the old row (revoked) as history. Recorded in the change stream."""
    import uuid
    from assistant_kernel.core import grants
    project = await one(c, "SELECT kind FROM core.projects WHERE project_id=%s", (project_id,))
    if project and project["kind"] == "chief_of_staff":
        raise InvalidResult("Chief of Staff cannot receive external directory grants; use Project Access")
    active = await one(c, """SELECT policy_json FROM core.project_grants WHERE project_id=%s AND resource_key=%s
                             AND grant_kind='file' AND status='active'""", (project_id, directory["key"]))
    directory = grants.distinct_key(directory, str(active["policy_json"].get("path")) if active else None)
    body, sha = grants.policy(directory)
    replaced = await one(c, """UPDATE core.project_grants SET status='revoked', revoked_at=now()
                       WHERE project_id=%s AND resource_key=%s AND grant_kind='file' AND status='active'
                       RETURNING grant_id""", (project_id, directory['key']))
    if replaced:
        await _cancel_grant_writer(c, project_id, replaced['grant_id'])
    await c.execute("""INSERT INTO core.project_grants(grant_id, project_id, grant_kind, resource_key, subject_kind,
                                                       policy_json, policy_sha256, approval_message_id)
                       VALUES (%s, %s, 'file', %s, 'project', %s, %s, %s)""",
                    (uuid.uuid4(), project_id, directory["key"], Jsonb(body), sha, approval_message_id))
    await insert_iteration(c, project_id, None, kind="grant", source=source, significance="major",
                           title=t("mx.grant_title", key=directory["key"],
                                    access=t("card.access_write" if directory["access"] == "write"
                                              else "card.access_read")),
                           reason=reason or directory["purpose"],
                           changes=[{"type": "grant", "target": directory["path"], "action": "add",
                                     "note": f"{directory['access']}: {directory['purpose']}"}],
                           facts={"approval_message_id": _str(approval_message_id)})


async def _cancel_grant_writer(c, project_id, grant_id):
    writer = await one(c, '''UPDATE core.pilot_writers w SET revoked=true FROM core.pilot_threads b
        WHERE w.project_id=%s AND w.grant_id=%s AND b.project_id=w.project_id AND b.holder=w.run_id
        AND b.holder_token=w.token AND b.generation=w.generation RETURNING w.run_id''', (project_id, grant_id))
    if writer:
        await c.execute('UPDATE core.runs SET cancel_requested=true WHERE run_id=%s', (writer['run_id'],))
        await c.execute('UPDATE core.pilot_threads SET paused=true WHERE project_id=%s', (project_id,))


async def revoke_grant(c, project_id: str, key: str, *, reason: str) -> bool:
    row = await one(c, """UPDATE core.project_grants SET status='revoked', revoked_at=now()
                          WHERE project_id=%s AND resource_key=%s AND grant_kind='file' AND status='active'
                          RETURNING grant_id,policy_json""", (project_id, key))
    if row:
        await _cancel_grant_writer(c, project_id, row['grant_id'])
        await insert_iteration(c, project_id, None, kind="grant", source="user", significance="major",
                               title=t("mx.revoke_title", key=key), reason=reason,
                               changes=[{"type": "grant", "target": str(row["policy_json"].get("path")),
                                         "action": "remove", "note": t("mx.revoked_by_user")}])
    return row is not None


async def record_task(c, task, state: str, reason: str, published_files: list[str] | None,
                      commits: list[dict] | None = None) -> None:
    """Every finished task leaves exactly one record: the PM's (approved with the release) when there is one,
    otherwise one built from the task itself — never blocking the close."""
    docs, files = task["documents"], list(published_files or [])
    # The release commits (ROUND5 §7): each repository's commit number; external folders' changed files join the
    # file list (the project folder's and the code repository's are the published files already).
    files += [f"grant://{done['repo']}/{f}" for done in commits or [] if done.get("repo") not in ("project", "code")
              for f in done.get("files") or []]
    bundle = (docs.get("implementation_report") or {}).get("bundle_sha") or ""
    facts = {"files": files, "close_reason": reason, "turns": task["turn_count"],
             **({"commit": bundle[4:]} if bundle.startswith("git:") else {}),
             **({"commits": [{"repo": done.get("repo"), "commit": done.get("commit")} for done in commits]}
                if commits else {}),
             **({"release_approval_message": task["approvals"]["release"].get("message_id")}
                if task["approvals"].get("release") else {})}
    if operations.active(task) and docs.get("operation_report"):
        facts["operation_report"] = docs["operation_report"].get("ref")
        facts["analysis_artifacts"] = docs["operation_report"].get("artifacts", [])
    kind = {"evolution": "review", "bootstrap": "bootstrap"}.get(task["kind"], "task")
    outcome = t("mx.outcome_completed" if state == "completed" else "mx.outcome_stopped",
                 reason=reason)
    common = {"source": task["origin"], "source_ref": task.get("source_ref"), "facts": facts, "outcome": outcome}
    if kind == "review":
        await _record_review(c, task, common)
        return
    record = (docs.get("implementation_report") or {}).get("iteration") if reason in RELEASED else None
    if record:
        await insert_iteration(c, task["project_id"], task["task_id"], kind=kind, **common,
                               **{k: record[k] for k in ("title", "reason", "changes", "significance", "verification",
                                                         "expected_effect", "measure", "followups")})
        return
    await insert_iteration(c, task["project_id"], task["task_id"], kind=kind, **common, title=task["goal"][:200],
                           reason=task.get("reason") or task["goal"], complete=reason not in RELEASED,
                           changes=[{"type": "file", "target": f.split("://", 1)[-1], "action": "modify", "note": ""}
                                    for f in files[:30]])


async def _record_review(c, task, common: dict[str, Any]) -> None:
    """A weekly review: what it found (its summary), which proposals became tasks, and its verdicts on earlier
    iterations, written back onto those rows."""
    summary = await one(c, """SELECT result->>'summary' AS summary FROM core.runs WHERE task_id=%s
                              AND run_type='pm_turn' AND status='succeeded' ORDER BY created_at DESC LIMIT 1""",
                        (task["task_id"],))
    queued = await all_rows(c, "SELECT goal, source_ref FROM core.tasks WHERE parent_task_id=%s ORDER BY created_at",
                            (task["task_id"],))
    proposal = task["documents"].get("improvement_proposal") or {}
    row = await insert_iteration(
        c, task["project_id"], task["task_id"], kind="review", **common,
        title=t("mx.review_title", date=f"{_now():%Y-%m-%d}"),
        reason=(summary or {}).get("summary") or task["goal"],
        followups="; ".join(f"{q['source_ref'] or ''} {q['goal']}".strip() for q in queued)
        or t("mx.no_followups"),
        changes=[{"type": "doc", "target": "improvement_proposal", "action": "add",
                  "note": t("mx.adopted", count=len(queued))}] if proposal else [])
    resolved, problems = await iterlog.resolve_effect_reviews(c, task["project_id"], proposal.get("effect_reviews"))
    if problems or proposal.get("effect_review_error"):
        await event(c, task["project_id"], "effect_review_invalid", task_id=task["task_id"], references=problems)
        await notify(c, task["project_id"], "supervisor", t("mx.effect_invalid"))
    for iteration_id, review in resolved.items():
        await c.execute("""UPDATE core.iterations SET effect_status=%s, effect_note=%s, effect_reviewed_in=%s
                           WHERE project_id=%s AND iteration_id=%s""",
                        (review["status"], str(review.get("note") or "")[:400], row["iteration_id"] if row else None,
                         task["project_id"], iteration_id))


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


async def activate_next(c, project_id: str) -> dict[str, Any] | None:
    active = await one(c, "SELECT task_id FROM core.tasks WHERE project_id=%s AND state = ANY(%s)",
                       (project_id, list(rules.ACTIVE_STATES)))
    if active:
        return None
    task = await one(c, """SELECT * FROM core.tasks WHERE project_id=%s AND state='queued'
                           ORDER BY created_at LIMIT 1 FOR UPDATE""", (project_id,))
    if task is None:
        return None
    task = await _update(c, task, stage="operate" if operations.active(task) else rules.INITIAL_STAGE[task["kind"]])
    if operations.active(task):
        return await to_pm(c, task, {"kind": "operation", "instruction": task["goal"]})
    if task["kind"] == "evolution":   # the weekly review runs unattended; the user decides on its proposals
        instruction = EVOLUTION_INSTRUCTION
        if task.get("review_profile") == "chief_of_staff":
            instruction = ("Review the user's stated goals, constraints and prior advice using this project's records "
                           "and explicitly authorized project reads. Separate facts, assumptions and missing coverage. "
                           "Propose concrete next steps in improvement_proposal; do not modify other projects or claim to "
                           "have sent requests. Use read_portfolio_snapshot for bounded authorized coverage; continue "
                           "pages as needed.")
        return await to_pm(c, task, {"kind": "instruction", "instruction": instruction})
    return await to_supervising(c, task, "start")


async def create_task(c, project_id: str, *, goal: str, origin: str, kind: str = "delivery",
                      source_message_id=None, parent_task_id=None,
                      idempotency_key: str | None = None, reason: str | None = None,
                      source_ref: str | None = None, execution_mode: str = "standard") -> dict[str, Any]:
    if execution_mode not in ("standard", "operation") or (execution_mode == "operation" and (kind != "delivery" or not source_message_id)):
        raise InvalidResult("operation mode requires a user-originated delivery")
    profile = None
    if kind == "evolution":
        project = await one(c, "SELECT kind FROM core.projects WHERE project_id=%s", (project_id,))
        profile = rules.review_profile(project["kind"])
    task = await one(
        c, """INSERT INTO core.tasks(project_id, kind, origin, goal, source_message_id,
                                     parent_task_id, idempotency_key, reason, source_ref, review_profile, execution_mode, track, created_at)
              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
              ON CONFLICT (idempotency_key) DO NOTHING RETURNING *""",
        (project_id, kind, origin, goal, source_message_id, parent_task_id, idempotency_key, reason, source_ref, profile, execution_mode, "quick" if execution_mode == "operation" else "full"))
    if task is None:
        return await one(c, "SELECT * FROM core.tasks WHERE idempotency_key=%s", (idempotency_key,))
    await event(c, project_id, "task_created", task_id=task["task_id"], origin=origin, kind=kind)
    await activate_next(c, project_id)
    return await one(c, "SELECT * FROM core.tasks WHERE task_id=%s", (task["task_id"],))


# ---------------------------------------------------------------- staleness

def is_cursor(task: dict[str, Any] | None, run: dict[str, Any]) -> bool:
    """True when `run` is the cursor the task is currently waiting on."""
    return bool(task and task["state"] in rules.CURSOR_RUN
                and rules.run_matches_state(task["state"], (run["run_type"], run["purpose"]))
                and run["base"].get("state_revision") == task["state_revision"])


# ---------------------------------------------------------------- run results

async def _return_staff_check(c, run, evidence):
    task = await load_task(c, run['task_id'])
    if not is_cursor(task, run):
        return False
    original = await one(c, """SELECT input FROM core.runs WHERE project_id=%s AND task_id=%s AND run_id=%s
        AND run_type='supervisor' AND purpose='evaluate'""",
        (run['project_id'], run['task_id'], run['input']['source_run']))
    await enqueue(c, run['project_id'], 'supervisor', 'evaluate',
                  {**original['input'], 'consulted_role': evidence}, task=task)
    return True


async def on_result(c, run: dict[str, Any], result: dict[str, Any], *, settings=None) -> bool | None:
    if run['run_type'] == 'role_turn' and run['purpose'] == 'skill_trial':
        from assistant_kernel.core import personnel
        return await personnel.finish_trial(c, settings, run, result)
    if run['run_type'] == 'role_turn' and run['purpose'] == 'first_assignment':
        inp = run['input']
        receipt = (result.get('pilot_receipt') or {}).get('work') or {}
        if result.get('outcome') == 'needs_pm':
            await notify(c, run['project_id'], 'pm', str(result['question']),
                         decision_id=inp['decision_id'], source_run=str(run['run_id']))
            return False
        if (result.get('outcome') != 'completed' or not isinstance(result.get('summary'), str)
                or not result['summary'].strip() or receipt.get('outcome') != 'completed'
                or receipt.get('summary') != result['summary']):
            raise InvalidResult('First assignment requires a matching completed work summary')
        await notify(c, run['project_id'], 'pm', result['summary'],
                     decision_id=inp['decision_id'], source_run=str(run['run_id']))
        return True
    if run['run_type'] == 'role_turn' and run['purpose'] in ('consult','new_question'):
        inp = run['input']
        evidence = {'role_id': inp['role_id'], 'work_id': inp['work_id'],
                    'accepted_run': inp.get('accepted_run') or str(run['run_id']), 'consultation_run': str(run['run_id']),
                    'outcome': result['outcome'], 'report': result.get('summary') or result.get('progress'),
                    'question': result.get('question')}
        if run.get('task_id'):
            evidence['stage_basis'] = inp['stage_basis']
            resumed = await _return_staff_check(c, run, evidence)
            return resumed and result['outcome'] == 'completed'
        await enqueue(c, run['project_id'], 'supervisor', 'consult', {**inp['source'], 'consulted_role': evidence})
        return run['purpose'] == 'new_question' and result['outcome'] == 'completed'
    if run["run_type"] == "supervisor" and run["purpose"] == "consult":
        return await _consult_result(c, run, result, settings=settings)
    if run["run_type"] == "supervisor" and run["purpose"] == "observe":
        return await _observe_result(c, run, result)
    if run["run_type"] == "triage":
        return await _triage_result(c, run, result, settings=settings)
    if run["run_type"] == "job":
        return await _job_result(c, run, result)
    task = await load_task(c, run["task_id"])
    if run["purpose"] == "review_input":
        return await _review_input_result(c, task, run, result)
    if not is_cursor(task, run):
        await event(c, run["project_id"], "stale_result", task_id=run["task_id"], run_id=run["run_id"])
        return False
    if run['input'].get('stage_assignment') and run['run_type'] == 'pm_turn':
        return await _stage_result(c, task, run, result, settings)
    if run['run_type'] == 'pm_turn' and run['input'].get('role_assignment') and task['stage'] == 'build':
        # The caller holds the project lock. Check membership, not message creation time:
        # even an older inbound message may have just been attached to this task.
        pending = await pending_inputs(c, task['task_id'])
        authority = run['input']['role_assignment']['authority']
        extra = pending
        if (extra or result.get('outcome') == 'needs_pm' or not operations.authorized(task)
                or task['documents']['operation_authority'] != authority):
            await event(c, task['project_id'], 'candidate_requires_pm_review', task_id=task['task_id'],
                        run_id=run['run_id'], candidate=(result.get('report') or {}).get('bundle_sha'),
                        pending_messages=[str(m['message_id']) for m in extra])
            task = await _update(c, task, turn_count=task['turn_count'] + 1)
            await to_pm(c, task, {'kind': 'operation', 'instruction':
                        'Review the retained candidate against the new task input.',
                        'candidate_run': str(run['run_id'])}, stage='operate')
            return False
        if settings is None or result.get('outcome') != 'completed' or not operations.within_budget(task):
            raise InvalidResult('delegated execution cannot submit a candidate for this task')
        from assistant_kernel.core.executors.delivery import register_role_candidate
        report = await asyncio.to_thread(register_role_candidate, settings, task, run, result)
        result = {**result, 'outcome': 'ready_for_validation', 'report': report}
        await c.execute('UPDATE core.runs SET result=%s WHERE run_id=%s', (Jsonb(result), run['run_id']))
    handler = {"pm_turn": _pm_result, "supervisor": _supervisor_result, "validation": _validation_result,
               "publish": _publish_result, "bootstrap": _bootstrap_result}[run["run_type"]]
    if run["run_type"] in ("publish", "pm_turn", "supervisor"):
        await handler(c, task, run, result, settings=settings)
    else:
        await handler(c, task, run, result)


async def _stage_result(c, task, run, result, settings):
    from assistant_kernel.core import stage_roles
    inp = run['input']
    role = inp['stage_assignment']['role_id']
    work = (result.get('pilot_receipt') or {}).get('work') or {}
    if not isinstance(work, dict):
        raise InvalidStageReceipt(role, 'Stage receipt work must be an object')
    if (await stage_roles.assignment(c, task, role, receipt_run=run) != inp['stage_assignment'] or
            work.get('outcome') != result.get('outcome') or inp['stage_basis'] != stage_roles.basis(task)):
        raise InvalidResult('Stage assignment or document versions changed')
    known_inputs = {str(message_id) for message_id in run['input'].get('known_inputs') or []}
    pending = [message for message in await pending_inputs(c, task['task_id'])
               if str(message['message_id']) not in known_inputs]
    if pending:
        await event(c, task['project_id'], 'stage_input_changed', task_id=task['task_id'], run_id=run['run_id'],
                    message_ids=[str(message['message_id']) for message in pending])
        await to_supervising(c, task, 'stage_input_changed', stage_role=role,
                             input_messages=[str(message['message_id']) for message in pending])
        return False
    if work.get('outcome') == 'needs_pm' and work.get('question'):
        question = {'id': 'stage_input', 'text': work['question']}
        if work.get('credential_request'):
            question['credential'] = work['credential_request']
            question['text'] = f"Project credential for {question['credential']['service']}: {question['credential']['purpose']}"
        await to_supervising(c, task, 'pm_questions', pm_questions=[question],
                             summary=work.get('progress', ''))
        return False
    if (work.get('outcome') != 'completed' or not isinstance(work.get('summary'), str)
            or not work['summary'].strip() or result.get('summary') != work['summary']):
        raise InvalidStageReceipt(role, 'Stage receipt requires an explicit summary matching the top-level summary')
    if role == 'release':
        item = inp['release_item']
        data = item['content']['data']
        expected = {'bundle_sha': data['bundle_sha'], 'review_sha': data['review_sha'],
                    'validation_sha': rules.validation_fingerprint(task)}
        if rules.move_error(task, 'release'):
            raise InvalidResult('Release is no longer eligible')
        for field, value in expected.items():
            if work.get(field) != value or field not in work:
                raise InvalidStageReceipt(role, f'Resubmit {field} from the current release brief')
        item['content']['message'] += '\n\n' + work['summary']
        data['coordination_run'] = str(run['run_id'])
        await to_awaiting(c, task, item)
        return
    if role != task['stage']:
        raise InvalidResult('Stage role does not match task')
    try:
        report = await asyncio.to_thread(stage_roles.record_document, settings, task, run, work)
    except stage_roles.InvalidStageReceipt as exc:
        raise InvalidStageReceipt(role, str(exc)) from exc
    outcome = 'ready_for_validation' if role == 'build' else 'completed'
    accepted = {**result, 'report': report, 'outcome': outcome}
    await c.execute('UPDATE core.runs SET result=%s WHERE run_id=%s', (Jsonb(accepted), run['run_id']))
    await _pm_result(c, task, run, accepted, settings=settings)


async def _pm_result(c, task, run, result, *, settings=None) -> None:
    outcome = result.get("outcome")
    docs = dict(task["documents"])
    report = result.get("report")
    if report:
        if report.get("kind") not in ("task_contract", "solution_design", "implementation_report", "review_report",
                                      "improvement_proposal", "operation_report") \
                or not report.get("sha256"):
            raise InvalidResult("report needs a known kind and sha256")
        if report["kind"] == "review_report":
            report = {**report, "run_id": str(run["run_id"])}
        docs[report["kind"]] = report
    for free in result.get("free_documents") or []:   # working notes, domain brief: saved without approval
        if free.get("kind") not in drafts.FREE_DOCUMENTS or not free.get("sha256"):
            raise InvalidResult("free documents need a known kind and sha256")
        docs[free["kind"]] = free
    # `seen`: fingerprints of what this session was given, so a resumed turn sends only what changed.
    # `turns`: how many turns this native session has run; a long one is rotated (ROUND3_PLAN 4.3).
    previous = task["pm_session"]
    same_session = run["input"].get("fresh_session") is False and previous.get("native_session_id") == result.get("session_id")
    session = {"stage": run["input"]["stage"], "native_session_id": result.get("session_id"),
               "config_sha256": result.get("config_sha256"), "seen": result.get("seen"),
               "turns": (previous.get("turns") or 1) + 1 if same_session else 1}
    task = await _update(c, task, documents=docs, pm_session=session, turn_count=task["turn_count"] + 1)
    summary = result.get("summary", "")
    if outcome == "completed" and result.get("route"):
        route = result["route"]
        identity = await one(c, "SELECT kind FROM core.projects WHERE project_id=%s", (run["project_id"],))
        if identity["kind"] != "chief_of_staff" or not isinstance(route, dict):
            raise InvalidResult("PM handoff proposals require Chief of Staff")
        quote = str(route.get("request_quote") or "").strip()
        message = await one(c, """SELECT * FROM core.messages WHERE task_id=%s AND project_id=%s
            AND direction='inbound' AND strpos(body->>'text', %s)>0 ORDER BY created_at DESC LIMIT 1""",
                            (task["task_id"], run["project_id"], quote))
        if not quote or not message or message["body"].get("handoff_from") or route.get("requires_images"):
            raise InvalidResult("handoff needs an explicit local text request")
        if not await _queue_handoff(c, run, message, route, summary, settings=settings):
            summary = t("mx.handoff_disabled")
    final_product_report = (str(task.get('source_ref') or '').startswith('product-run:') and
                            operations.active(task) and outcome == 'completed' and report and
                            report.get('kind') == 'operation_report')
    if summary and not final_product_report:
        pid = task["project_id"]
        await notify(c, pid, "pm", t("mx.pm_summary", stage=i18n.stage_name(task["stage"]),
                                      summary=summary), task_id=task["task_id"])
    if operations.active(task) and outcome == "completed" and task["stage"] == "operate" and report and report["kind"] == "operation_report":
        if not report.get("operation_checked"):
            raise InvalidResult("operation report needs executor-checked artifacts and content")
        await close(c, task, "completed", "operation_completed")
        return
    if operations.active(task) and outcome == "return_to_requirements":
        if task["stage"] != "operate":
            return await to_supervising(c, task, "pm_return", target="operate", summary=summary)
        return await to_supervising(c, task, "pm_return", target="requirements", summary=summary)
    if operations.active(task) and not operations.within_budget(task) and outcome not in ("needs_input", "ready_for_validation"):
        await to_awaiting(c, task, _raw_pm_questions(task, [{"id": "operation_limit", "text": t("mx.operation_limit")}]))
        return
    if outcome == "needs_input":
        questions = _checked_questions(result.get("questions"))
        if operations.active(task):
            await to_awaiting(c, task, _raw_pm_questions(task, questions))
            return
        if any(isinstance(q.get("credential"), dict) or isinstance(q.get("model_setup"), dict) for q in questions):
            # A credential or a model vendor key goes straight to the user (Kernel stores the answer, ROUND5 D8 and
            # assistant-model-routing); no relay that could drop the marker.
            await to_awaiting(c, task, _raw_pm_questions(task, questions, t("mx.pm_credentials")))
        else:
            await to_supervising(c, task, "pm_questions", pm_questions=questions, summary=summary)
    elif outcome == "ready_for_validation":
        if task["stage"] != "build" or not (docs.get("implementation_report") or {}).get("bundle_sha"):
            raise InvalidResult("validation needs the build stage and an implementation_report with bundle_sha")
        await to_validating(c, task)
    elif outcome in ("completed", "failed"):
        await to_supervising(c, task, "pm_" + outcome, summary=summary)
    elif outcome in ("return_to_requirements", "return_to_design"):
        await to_supervising(c, task, "pm_return", target=outcome.removeprefix("return_to_"), summary=summary)
    else:
        raise InvalidResult(f"unknown PM outcome {outcome!r}")


async def _newer_input(c, task_id, since) -> dict[str, Any] | None:
    """The latest user input the task got after `since`: a message written then, or an earlier message attached then
    (triaged first while daily operations is on)."""
    return await one(c, """SELECT message_id FROM (
            SELECT message_id, created_at AS at FROM core.messages
             WHERE task_id=%s AND direction='inbound' AND created_at > %s
            UNION ALL
            SELECT (payload->>'message_id')::uuid, created_at FROM core.task_events
             WHERE task_id=%s AND kind='input_attached' AND created_at > %s) newer
        ORDER BY at DESC LIMIT 1""", (task_id, since, task_id, since))


async def _supervisor_result(c, task, run, result, *, settings=None) -> None:
    newer = await _newer_input(c, task["task_id"], run["started_at"])
    if newer:
        # The user said something while Supervisor was thinking: evaluate again with it.
        await enqueue(c, task["project_id"], "supervisor", "evaluate", run["input"], task=task)
        await event(c, task["project_id"], "supervisor_reevaluate", task_id=task["task_id"], run_id=run["run_id"])
        return
    if isinstance(result.get('propose_personnel'), dict):
        from assistant_kernel.core import personnel
        try:
            item = await personnel.item(c, settings, task['project_id'], result['propose_personnel'], 'task', task['task_id'])
        except (ValueError, OSError) as exc:
            return await to_pm(c, task, {'instruction': f'岗位提案需修订：{exc}'})
        return await to_awaiting(c, task, item)
    if result.get('decision') == 'ask_staff':
        if run['input'].get('reason') != 'pm_completed' or run['input'].get('consulted_role'):
            raise InvalidResult('A completed PM turn permits one staff check before deciding the next step')
        return await _ask_staff(c, run, result.get('ask_staff') or {}, task=task)
    selected = result.get('execution_role')
    from assistant_kernel.core import gitdelivery
    if (isinstance(selected, str) and settings is not None and not gitdelivery.config(settings, task['project_id'])
            and operations.active(task) and task['stage'] == 'operate'
            and result.get('decision') == 'propose_next' and result.get('target_stage') == 'build'):
        registered = await one(c, '''SELECT r.role_id,r.config_sha256,b.generation FROM core.pilot_roles r
            JOIN core.pilot_threads b USING(project_id) WHERE r.project_id=%s AND r.role_id=%s AND r.active
            AND b.dispatch_mode='team' AND b.role_delivery AND NOT b.paused''', (task['project_id'], selected))
        if registered:
            item = _supervisor_item(task, run['input'], result)
            content = item['content']
            content['role_assignment'] = dict(registered)
            content['role_inputs'] = [str(m['message_id']) for m in await pending_inputs(c, task['task_id'])]
            content['message'] += (f"\n岗位 {selected} 将在项目共享线程读取本卡简报及获准目标文件，"
                                   "提交文本候选供验证。")
            return await to_awaiting(c, task, item)
    if operations.active(task) and result.get("decision") == "propose_next":
        target = result.get("target_stage") or task["stage"]
        if (target in ("operate", "build") and operations.within_budget(task)
                and not _inferred(result.get("inferred_intent"))
                and not (target == "build" and task["stage"] == "operate" and operations.expanded(task))):
            if target == "build" and task["stage"] == "operate":
                try:
                    authority = operations.authority(task)
                except ValueError as exc:
                    raise InvalidResult(str(exc)) from exc
                task = await _update(c, task, documents={**task["documents"], "operation_authority": authority})
            error = rules.move_error(task, target) or (result.get("_model_gates") or {}).get("quick", {}).get(target)
            if error:
                raise InvalidResult(error)
            instruction = str(result.get("instruction") or "").strip()
            if not instruction:
                raise InvalidResult("automatic operation progress requires an instruction")
            await event(c, task["project_id"], "operation_advance", task_id=task["task_id"], target=target)
            await to_pm(c, task, {"kind": "operation", "instruction": instruction}, stage=target)
            return
    item = _supervisor_item(task, run['input'], result)
    if item['content'].get('decision') == 'release':
        from assistant_kernel.core import stage_roles
        slot = await stage_roles.assignment(c, task, 'release')
        if slot:
            # Preserve the current stage so rejection and release gates still see the original transition.
            task = await _update(c, task, state='pm')
            await enqueue(c, task['project_id'], 'pm_turn', 'default', {
                'stage': 'release', 'stage_assignment': slot, 'stage_basis': stage_roles.basis(task),
                'release_item': item}, task=task)
            return
    await to_awaiting(c, task, item)


INFERRED_ITEMS = 3


def _inferred(items) -> list[dict[str, str]]:
    """Supervisor's guesses at what the user meant but did not (fully) say: each a text and its basis; at most three.
    They ride on the card for the user to see, reach the PM marked as hypotheses, and stay in the ledger."""
    found = []
    for item in items if isinstance(items, list) else []:
        text = str((item.get("text") if isinstance(item, dict) else item) or "").strip()[:300]
        basis = str(item.get("basis") or "").strip()[:200] if isinstance(item, dict) else ""
        if text:
            found.append({"text": text, "basis": basis})
    return found[:INFERRED_ITEMS]


def _supervisor_item(task, run_input: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    if task["kind"] == "evolution" and result.get("decision") in ("propose_complete", "propose_followups"):
        problem = (task["documents"].get("improvement_proposal") or {}).get("effect_review_error")
        if problem:
            raise InvalidResult("the effect review must be corrected in operate: " + problem)
    """Turn a Supervisor decision into the task's card item, enforcing Kernel rules."""
    decision = result.get("decision")
    message = result.get("message", "")
    if decision == "relay_pm_questions" and run_input.get("reason") != "pm_questions":
        decision = "ask_user"   # no PM questions are pending: the model just means "ask the user"
    if run_input.get("reason") == "pm_questions":
        pm_questions = run_input["pm_questions"]
        if (any('credential' in q or 'model_setup' in q for q in pm_questions)
                or decision != "relay_pm_questions" or not _covers(pm_questions, result)):
            return _raw_pm_questions(task, pm_questions)
        return cards.new_item(target_kind="task", target_id=str(task["task_id"]), kind="questions",
                              origin="pm", deliver_to="pm",
                              content={"message": message, "questions": _checked_questions(result["questions"]),
                                       "pm_questions": pm_questions, "suggested": result.get("suggested", {})})
    if decision == 'wait_for_receipt':
        condition = result.get('condition')
        if not isinstance(condition, str) or not condition.strip():
            raise InvalidResult('wait_for_receipt requires the missing evidence condition')
        receipt_kind = result.get('receipt_kind', 'external')
        if receipt_kind == 'candidate_validation':
            bundle = (task['documents'].get('implementation_report') or {}).get('bundle_sha')
            if not bundle or result.get('bundle_sha') != bundle:
                raise InvalidResult('Candidate wait requires the current implementation bundle_sha')
            requirement = {'kind': receipt_kind, 'bundle_sha': bundle}
            question = f'Run ID for passed Kernel validation of candidate {bundle}'
            message = question
        elif receipt_kind == 'external':
            requirement = {'kind': receipt_kind}
            message = condition.strip()
            question = 'Use revise to provide the external receipt or change the requested scope.'
        else:
            raise InvalidResult('Unknown wait receipt kind')
        return cards.new_item(target_kind='task', target_id=str(task['task_id']), kind='questions',
                              origin='supervisor', deliver_to='supervisor', content={
                                  'message': message, 'wait_for_receipt': True, 'receipt_requirement': requirement,
                                  'questions': [{'id': 'receipt_run', 'text': question,
                                                 'required': receipt_kind == 'candidate_validation'}]})
    if decision == "ask_user":
        return cards.new_item(target_kind="task", target_id=str(task["task_id"]), kind="questions",
                              origin="supervisor", deliver_to="supervisor",
                              content={"message": message, "questions": _checked_questions(result.get("questions"))})
    if decision == "propose_next":
        target = result.get("target_stage") or task["stage"]
        gates = result.get("_model_gates") or {}   # Kernel facts from the executor (Model plan, assistant-model-routing)
        if target == "release":
            error = rules.move_error(task, "release") or gates.get(task.get("track", "full"), {}).get("release")
            if error:
                raise InvalidResult(error)
            bundle = rules.validated_bundle(task)
            record = (task["documents"].get("implementation_report") or {}).get("iteration") or {}
            return _decision(task, "release", message or t("mx.release_q"),
                             bundle_sha=bundle, review_sha=rules.doc_sha(task, "review_report"),
                             record=record.get("title"), major=record.get("significance") == "major")
        if not result.get("instruction"):
            raise InvalidResult("propose_next needs an instruction")
        # The Supervisor may propose a track; executing the card confirms it (R2.3).
        if operations.active(task):
            track = "full" if target == "requirements" else "quick"
        else:
            track = result.get("track") if result.get("track") in rules.TRACKS else task.get("track", "full")
        planned = {**task, "track": track}
        operation_authority = None
        if operations.active(task) and target == "build" and task["stage"] == "operate":
            operation_authority = operations.authority(task)
            planned = {**planned, "documents": {**task["documents"], "operation_authority": operation_authority}}
            message = (message + "\n" + t("mx.operation_scope_confirm",
                       targets=", ".join(operation_authority["scope"]["targets"]))).strip()
        approve = rules.approvals_needed(planned, target)
        error = rules.move_error(planned, target, approving=tuple(approve)) or gates.get(track, {}).get(target)
        if error:
            raise InvalidResult(error)
        shas = {kind: rules.doc_sha(task, rules.DOCUMENT_FOR_APPROVAL[kind]) for kind in approve}
        return cards.new_item(target_kind="task", target_id=str(task["task_id"]), kind="next_step",
                              origin="supervisor", deliver_to="pm",
                              content={"message": message, "instruction": result["instruction"],
                                       "inferred_intent": _inferred(result.get("inferred_intent")),
                                       "target_stage": target, "approve": approve, "doc_shas": shas,
                                       **({"display_design_sha": design_sha} if
                                          (design_sha := rules.doc_sha(task, "solution_design")) else {}),
                                       **({"operation_authority": operation_authority} if operation_authority else {}),
                                       "track": track, "track_changed": track != task.get("track", "full")})
    if decision in ("propose_complete", "propose_cancel"):
        return _decision(task, decision.removeprefix("propose_"), message)
    if decision == "propose_followups":
        followups = _followups(result.get("tasks"))
        if not followups or len(followups) > MAX_FOLLOWUPS:
            raise InvalidResult(f"propose_followups needs 1–{MAX_FOLLOWUPS} task goals")
        return _decision(task, "followups", message or t("mx.followups_q"), tasks=followups)
    if decision == "propose_grant":   # the Supervisor executor checked the directory first
        if not result.get("_grant"):
            raise InvalidResult(f"propose_grant needs a valid directory: {result.get('_grant_error') or 'missing'}")
        return _decision(task, "grant", message or t("mx.grant_q"), directory=result["_grant"])
    if decision == "propose_project":
        if "project_management" not in (result.get("_capabilities") or ()):
            raise InvalidResult("only a project with the project_management capability can create projects")
        if task["kind"] != "bootstrap":   # first agree a charter with the user, in a project-creation task
            goal = str(result.get("goal") or "").strip()
            if not goal:
                raise InvalidResult("propose_project outside a project-creation task needs a goal")
            return _decision(task, "project_task", message or t("mx.project_task_q"),
                             goal=goal, reason=str(result.get("reason") or "").strip())
        contract = task["documents"].get("task_contract") or {}
        if not contract.get("spec"):
            raise InvalidResult("the charter has no valid creation parameters yet: "
                                + (contract.get("spec_error") or "no charter document"))
        spec = contract["spec"]
        return _decision(task, "create_project",
                         message or t("mx.create_project_q", project_id=spec["project_id"]),
                         spec=spec, doc_sha=contract["sha256"])
    raise InvalidResult(f"unsupported Supervisor decision {decision!r}")


def _followups(items) -> list[dict[str, str]]:
    """Follow-up tasks as {goal, reason}; a plain string is a goal without a stated reason."""
    followups = []
    for item in items or []:
        goal, reason = (item.get("goal"), item.get("reason")) if isinstance(item, dict) else (item, "")
        ref = str(item.get("ref") or "").strip()[:20] if isinstance(item, dict) else ""
        if str(goal or "").strip():
            followups.append({"goal": str(goal).strip(), "reason": str(reason or "").strip(), "ref": ref})
    return followups


def _covers(pm_questions: list[dict], result: dict[str, Any]) -> bool:
    required = {q["id"] for q in pm_questions if q.get("required", True)}
    covered = {pm_id for q in result.get("questions") or [] for pm_id in q.get("covers", [])}
    return required <= covered | set(result.get("suggested") or {})


def _raw_pm_questions(task, pm_questions, message: str | None = None) -> dict[str, Any]:
    return cards.new_item(target_kind="task", target_id=str(task["task_id"]), kind="questions",
                          origin="kernel", deliver_to="pm",
                          content={"message": message or t("mx.pm_raw"), "questions": pm_questions,
                                   "pm_questions": pm_questions})


def _checked_questions(questions) -> list[dict[str, Any]]:
    if not questions or not all(isinstance(q, dict) and q.get("id") and q.get("text") for q in questions):
        raise InvalidResult("questions need an id and text")
    if len({q["id"] for q in questions}) != len(questions):
        raise InvalidResult("question ids must be unique")
    _check_secret_markers(questions)
    return questions


def _check_secret_markers(questions):
    for q in questions:
        if 'credential' in q and 'model_setup' in q:
            raise InvalidResult('credential and model_setup are mutually exclusive')
        if 'credential' in q and not (isinstance(q['credential'], dict) and q['credential'].get('key')):
            raise InvalidResult('credential metadata requires a key name')
        if 'model_setup' in q and not isinstance(q['model_setup'], dict):
            raise InvalidResult('model_setup metadata requires an object')


def _decision(task, decision: str, text: str, **data: Any) -> dict[str, Any]:
    return cards.new_item(target_kind="task", target_id=str(task["task_id"]), kind="decision", origin="kernel",
                          content={"decision": decision, "message": text,
                                   "actions": list(DECISION_ACTIONS[decision]), "data": data})


async def _validation_result(c, task, run, result) -> None:
    docs = dict(task["documents"])
    docs["validation"] = {"bundle_sha": run["input"]["bundle_sha"], "passed": bool(result.get("passed")),
                          "report": result.get("report")}
    if operations.active(task):
        docs["validation"]["operation_authority"] = run["input"].get("operation_authority")
    task = await _update(c, task, documents=docs)
    await to_supervising(c, task, "validation_passed" if result.get("passed") else "validation_failed")


async def _publish_result(c, task, run, result, *, settings=None) -> None:
    outcome = result.get("outcome")
    if outcome == "published":
        await _finish_publish(c, task, result, "published", settings=settings, run=run)
    elif outcome == "failed":
        await to_supervising(c, task, "publish_failed", error=result.get("error"))
    else:
        await to_awaiting(c, task, _decision(task, "reconcile", t("mx.reconcile_unsure")))


async def _finish_publish(c, task, result, reason, *, settings=None, run=None):
    if settings is not None and run:
        from assistant_kernel.core.model_plan import activate_release
        try:
            receipt = activate_release(settings, task, run)
        except (ValueError, OSError):
            return await to_awaiting(c, task, _decision(task, "reconcile", t("mx.reconcile_unsure")))
        if receipt:
            await event(c, task["project_id"], "model_routes_activated", task_id=task["task_id"], **receipt)
    if "manifest_sha" in result:
        await event(c, task["project_id"], "runtime_manifest_published", task_id=task["task_id"],
                    manifest_sha=result["manifest_sha"])
    closed = await close(c, task, "completed", reason, published_files=result.get("files"), commits=result.get("commits"))
    if result.get("note"):
        await notify(c, task["project_id"], "pm", str(result["note"])[:1000], task_id=task["task_id"])
    return closed


async def _bootstrap_result(c, task, run, result) -> None:
    project_id = str(result.get("project_id") or run["input"].get("spec", {}).get("project_id") or "")
    if result.get("outcome") != "created":
        if project_id:
            await c.execute("""UPDATE core.project_lifecycle SET lifecycle_state='failed', updated_at=now()
                WHERE project_id=%s AND lifecycle_state='pending'""", (project_id,))
        await to_supervising(c, task, "bootstrap_failed", error=result.get("error"))
        return
    channels, guild = result.get("channels") or {}, result.get("guild_id")
    links = "\n".join(f"- #{role}: https://discord.com/channels/{guild}/{channels[key]}"
                      for role, key in (("pm", "pm_channel_id"), ("supervisor", "supervisor_channel_id"))
                      if channels.get(key) and guild)
    await notify(c, task["project_id"], "pm",
                 (t("mx.project_created", project_id=result["project_id"]) + "\n" + links).rstrip(),
                 task_id=task["task_id"])
    spec = run["input"]["spec"]   # the new project's stream starts with its own creation
    pending = await one(c, "SELECT 1 FROM core.project_lifecycle WHERE project_id=%s AND lifecycle_state='pending'", (project_id,))
    if pending:
        from assistant_kernel.core.project_access import write_policy_in_transaction
        await write_policy_in_transaction(c, project_id, 0, spec.get("project_access") or {},
            origin="creation", provenance={"source_task_id": str(task["task_id"])}, allow_expired=True)
        await c.execute("""UPDATE core.projects SET settings = settings || %s, updated_at=now()
            WHERE project_id=%s""", (Jsonb({"display_name": spec.get("display_name"), "purpose": spec.get("purpose")}), project_id))
        await c.execute("""UPDATE core.project_lifecycle SET lifecycle_state='ready', ready_at=now(), updated_at=now()
            WHERE project_id=%s AND lifecycle_state='pending'""", (project_id,))
    for directory in spec.get("directories") or []:   # checked when the charter was saved, approved with it
        await grant_directory(c, result["project_id"], directory,
                              reason=t("mx.created_grant_reason", purpose=directory["purpose"]))
    await insert_iteration(c, result["project_id"], None, kind="bootstrap", source="user",
                           source_ref=f"bootstrap:{task['project_id']}:{str(task['task_id'])[:8]}",
                           title=t("mx.created_title",
                                    name=spec.get("display_name") or result["project_id"]),
                           reason=task.get("reason") or task["goal"], significance="major",
                           changes=[{"type": "charter", "target": "knowledge/charter.md", "action": "add",
                                     "note": str(spec.get("purpose") or "")[:300]}],
                           facts={"files": list(result.get("files") or []), "created_by_task": str(task["task_id"])})
    await close(c, task, "completed", "project_created")


async def _propose_new_task(c, run, proposal: dict[str, Any], message_id, *, after: str | None = None,
                            source_ref: str | None = None, job_id: str | None = None) -> None:
    """A "create a new task?" card item; on approval the task queues behind any active one (activate_next).
    `source_ref`/`job_id`: the operational observation it came from (daily operations), kept on the task."""
    if not isinstance(proposal, dict) or not str(proposal.get("goal") or "").strip():
        raise InvalidResult("propose_new_task needs a goal")
    text = str(proposal.get("message") or t("mx.new_task_q"))
    if after:
        text += "\n" + t("mx.new_task_after", after=after[:60])
    data = {"goal": str(proposal["goal"]).strip(), "source_message_id": _str(message_id),
            **({"source_ref": source_ref} if source_ref else {}), **({"job_id": job_id} if job_id else {})}
    await cards.add_item(c, run["project_id"], cards.new_item(
        target_kind="consultation", target_id=str(run["run_id"]), kind="decision", origin="supervisor",
        content={"decision": "new_task", "message": text, "actions": list(DECISION_ACTIONS["new_task"]),
                 "data": data}))


async def _review_input_result(c, task, run, result) -> None:
    item = cards.task_item(await cards.open_card(c, run["project_id"]), run["task_id"]) if task else None
    if not task or task["state"] != "awaiting_user" or not item or item["item_id"] != run["base"].get("item_id"):
        await event(c, run["project_id"], "stale_result", task_id=run["task_id"], run_id=run["run_id"])
        return
    if result.get("profile_observations"):
        message = await one(c, "SELECT user_id FROM core.messages WHERE message_id=%s", (run["input"]["message_id"],))
        await _record_profile(c, run, message or {"user_id": None}, result["profile_observations"])
    if result.get("propose_new_task"):   # the user's new message is a separate piece of work (system map F8)
        await _propose_new_task(c, run, result["propose_new_task"], run["input"]["message_id"], after=task["goal"])
    if result.get("decision") != "keep":
        item = await _upgrade_item(c, task, item, result.get("item") or {})
    newer = await _newer_input(c, task["task_id"], run["started_at"])
    if newer:   # the user wrote again while this review ran: review the card once more
        await enqueue(c, task["project_id"], "supervisor", "review_input", {"message_id": str(newer["message_id"])},
                      task=task, base={"item_id": item["item_id"]})


async def _upgrade_item(c, task, old_item, proposal: dict[str, Any]) -> None:
    run_input = {}
    if old_item["deliver_to"] == "pm" and old_item["content"].get("pm_questions"):
        run_input = {"reason": "pm_questions", "pm_questions": old_item["content"]["pm_questions"]}
    new = _supervisor_item(task, run_input, proposal)
    await cards.replace_task_item(c, task["project_id"], task["task_id"], new)
    await event(c, task["project_id"], "card_upgraded", task_id=task["task_id"],
                old_item=old_item["item_id"], new_item=new["item_id"])
    return new


async def _ask_staff(c, run, selection, *, task=None):
    brief = selection.get('question')
    if not isinstance(brief, str) or not 0 < len(brief.strip()) <= 2400:
        raise InvalidResult('A specialist needs a bounded shared question')
    row = await one(c, '''SELECT r.role_id,r.config_sha256,b.generation FROM core.pilot_roles r
        JOIN core.pilot_threads b USING(project_id) WHERE r.project_id=%s AND r.role_id=%s AND r.active
        AND b.dispatch_mode='team' AND b.role_delivery AND NOT b.paused AND COALESCE(r.appointment->'pending_skills','[]'::jsonb)='[]'::jsonb''',
        (run['project_id'], str(selection.get('role_id'))))
    if not row:
        if task is not None:
            evidence = {'role_id': selection.get('role_id'), 'outcome': 'unavailable'}
            await enqueue(c, run['project_id'], 'supervisor', 'evaluate',
                          {**run['input'], 'consulted_role': evidence}, task=task)
            return
        raise InvalidResult('Selected specialist is unavailable for this consultation')
    source = {k:run['input'][k] for k in ('message_id','context_task_id') if k in run['input']}
    check = {**row, 'source': source, 'work_id': 'question:'+str(run['run_id']),
             'shared_question': brief.strip(), 'source_run': str(run['run_id'])}
    if task is not None:
        from assistant_kernel.core import stage_roles
        check['stage_basis'] = {**stage_roles.basis(task), 'stage': task['stage'],
                                'candidate_sha': (task['documents'].get('implementation_report') or {}).get('bundle_sha')}
    await enqueue(c, run['project_id'], 'role_turn', 'new_question', check, task=task)


async def _consult_result(c, run, result, *, settings=None) -> None:
    if isinstance(result.get('ask_staff'), dict) and not run['input'].get('consulted_role'):
        return await _ask_staff(c, run, result['ask_staff'])
    selection = result.get('consult_work')
    if isinstance(selection, dict) and not run['input'].get('consulted_role'):
        row = await one(c, '''SELECT r.config_sha256,b.generation,w.role_id,w.work_id,w.accepted_run
            FROM core.pilot_role_work w JOIN core.pilot_roles r USING(project_id,role_id)
            JOIN core.pilot_threads b USING(project_id) JOIN core.runs a ON a.run_id=w.accepted_run
            WHERE w.project_id=%s AND w.role_id=%s AND w.work_id=%s AND w.accepted_run::text=%s
            AND b.dispatch_mode='team' AND b.role_delivery AND NOT b.paused AND r.active AND a.result->'pilot_receipt'->>'generation'=b.generation::text
            AND a.result->'pilot_receipt'->>'config_sha256'=r.config_sha256''',
            (run['project_id'], str(selection.get('role_id')), str(selection.get('work_id')),
             str(selection.get('accepted_run'))))
        if row:
            await enqueue(c, run['project_id'], 'role_turn', 'consult', {
                **row, 'accepted_run': str(row['accepted_run']), 'source_run': str(run['run_id']),
                'source': {k: run['input'][k] for k in ('message_id','context_task_id') if k in run['input']}})
            return
    if not result.get("reply"):
        raise InvalidResult("a consultation must reply to the user")
    message = await one(c, "SELECT * FROM core.messages WHERE message_id=%s", (run["input"]["message_id"],))
    chat = {"channel": message["channel"], "chat_id": message["chat_id"], "user_id": message["user_id"]}
    link = {}
    if isinstance(result.get("route"), dict) and not message["body"].get("handoff_from"):
        if message["body"].get("images") or (result["route"].get("requires_images") and result.get("_input_images")):
            result = {**result, "reply": t("gw.image_route")}
        elif await _is_chief_of_staff(c, run["project_id"]):
            if not await _queue_handoff(c, run, message, result["route"], result["reply"], settings=settings):
                result = {**result, "reply": t("mx.handoff_disabled")}
        elif "routing" in (result.get("_capabilities") or ()):
            link = {"link_message": str(await _route(c, run["project_id"], message, result["route"]))}
    await notify(c, run["project_id"], "supervisor", result["reply"], chat=chat, **link)
    await _record_profile(c, run, message, result.get("profile_observations"))
    if result.get("propose_new_task"):
        await _remember_image_context(c, message, result)
        await _propose_new_task(c, run, result["propose_new_task"], message["message_id"])
    setup_questions = result.get("model_setup_questions")
    if setup_questions:
        questions = _checked_questions(setup_questions)
        if not all(isinstance(q.get("model_setup"), dict) for q in questions):
            raise InvalidResult("model setup consultation questions need model_setup metadata")
        await cards.add_item(c, run["project_id"], cards.new_item(
            target_kind="consultation", target_id=str(run["run_id"]), kind="questions", origin="supervisor",
            content={"message": t("mx.model_setup_q"), "questions": questions, "model_setup_only": True}))
    if isinstance(result.get('propose_personnel'), dict):
        from assistant_kernel.core import personnel
        try:
            item = await personnel.item(c, settings, run['project_id'], result['propose_personnel'], 'consultation', run['run_id'])
            await cards.add_item(c, run['project_id'], item)
        except (ValueError, OSError) as exc:
            await notify(c, run['project_id'], 'supervisor', f'岗位提案需修订：{exc}', chat=chat)
    proposal = result.get("propose_model_change")
    if isinstance(proposal, dict) and settings is not None:
        from assistant_kernel.core import models, model_gateway
        try:
            if proposal.get("scope", "project") != "project":
                raise ValueError("this action changes an existing project purpose; global defaults need a Kernel configuration task")
            purpose, name = str(proposal.get("purpose") or ""), str(proposal.get("profile") or "")
            data = models.load(settings)
            old_name = ((data.get("projects") or {}).get(run["project_id"]) or {}).get("purposes", {}).get(purpose)
            if not old_name:
                raise ValueError("purpose is not released; adding a capability requires a product task")
            old = models.profiles(settings, data)[old_name]
            capability = old.get("capability", "agent")
            selected = models.route(settings, capability, profile=name, data=data)
            if capability == "embedding" and name != old_name:
                raise ValueError("embedding changes require an index migration task")
            state = model_gateway.availability(settings, selected)
            if not state["callable"]:
                raise ValueError(f"target model requires setup before proposing this change: {state}")
            if capability != "agent" and not state["verified"]:
                raise ValueError("target capability needs a successful build preflight before operation switching; use a product task")
            change = {"purpose": purpose, "profile": name, "before": old_name, "capability": capability,
                      "expected_version": models.version(data), "reason": str(proposal.get("reason") or "")[:1000]}
            await cards.add_item(c, run["project_id"], cards.new_item(
                target_kind="consultation", target_id=str(run["run_id"]), kind="decision", origin="supervisor",
                content={"decision": "model_change", "message": t("mx.model_change_q", purpose=purpose,
                         before=old_name, profile=name), "actions": ["approve", "reject"], "data": change}))
        except (ValueError, KeyError) as exc:
            await notify(c, run["project_id"], "supervisor", t("mx.model_change_error", error=str(exc)))
    shared = result.get("propose_shared_update")
    if isinstance(shared, dict) and "shared_context" in (result.get("_capabilities") or ()):
        project_kind = await one(c, "SELECT kind FROM core.projects WHERE project_id=%s", (run["project_id"],))
        if not project_kind or project_kind["kind"] != "chief_of_staff":
            shared = None
    if isinstance(shared, dict) and "shared_context" in (result.get("_capabilities") or ()):
        await cards.add_item(c, run["project_id"], cards.new_item(
            target_kind="consultation", target_id=str(run["run_id"]), kind="decision", origin="supervisor",
            content={"decision": "shared_update", "message": t("mx.shared_q"),
                     "actions": list(DECISION_ACTIONS["shared_update"]), "data": _shared_update(shared)}))
    if result.get("_grant_error"):
        await notify(c, run["project_id"], "supervisor", t("mx.grant_refused",
                                                            error=result["_grant_error"]), chat=chat)
    if result.get("_grant"):   # a directory the user asked for in the Supervisor channel, checked by the executor
        await cards.add_item(c, run["project_id"], cards.new_item(
            target_kind="consultation", target_id=str(run["run_id"]), kind="decision", origin="supervisor",
            content={"decision": "grant", "message": t("mx.grant_q"),
                     "actions": list(DECISION_ACTIONS["grant"]),
                     "data": {"directory": result["_grant"]}}))
    upgrade = result.get("upgrade")
    context_task = run["input"].get("context_task_id")
    if upgrade and context_task:
        task = await load_task(c, context_task)
        item = cards.task_item(await cards.open_card(c, run["project_id"]), context_task)
        if task and task["state"] == "awaiting_user" and item:
            await _upgrade_item(c, task, item, upgrade)


PROFILE_ITEMS, PROFILE_ITEM_CHARS = 5, 300


async def _record_profile(c, run, message, items) -> None:
    """Collaboration preferences or corrections the user stated, noted by Supervisor (consult / review_input):
    recorded here, appended to knowledge/user-profile.md by vault_sync, and the user is told what was noted."""
    if not isinstance(items, list):
        return
    notes = [str(i).strip()[:PROFILE_ITEM_CHARS] for i in items if str(i or "").strip()][:PROFILE_ITEMS]
    if not notes:
        return
    await event(c, run["project_id"], "profile_observed", task_id=run.get("task_id"), run_id=run["run_id"],
                source_run=str(run["run_id"]), user_id=message["user_id"], items=notes)
    await notify(c, run["project_id"], "supervisor", t("mx.profile_noted",
                                                        notes="; ".join(notes)[:600]), task_id=run.get("task_id"))


async def _source_user(c, task) -> str | None:
    """The user whose message started the task (the creation task's user profile goes to the new project)."""
    row = await one(c, "SELECT user_id FROM core.messages WHERE message_id=%s", (task["source_message_id"],)) \
        if task.get("source_message_id") else None
    return (row or {}).get("user_id")


async def _remember_image_context(c, message, result):
    """Carry the executor-selected image context into a later task, without inventing an upload."""
    refs = result.get("_input_images")
    if refs and refs != message["body"].get("images"):
        if any(ref.get("project_id") != message["project_id"] for ref in refs):
            raise InvalidResult("image context belongs to another project")
        message["body"] = {**message["body"], "image_context": refs}
        await c.execute("UPDATE core.messages SET body=%s WHERE message_id=%s",
                        (Jsonb(message["body"]), message["message_id"]))


async def _task_from_message(c, project_id: str, message: dict[str, Any], *, goal: str,
                             reason: str | None = None, kind: str = "delivery", execution_mode: str = "standard") -> dict[str, Any]:
    task = await create_task(c, project_id, goal=goal, origin="user", source_message_id=message["message_id"],
                             reason=reason, kind=kind, execution_mode=execution_mode, idempotency_key=f"message-task:{message['message_id']}")
    await c.execute("UPDATE core.messages SET task_id=%s, consumed_by_run_id=NULL WHERE message_id=%s",
                    (task["task_id"], message["message_id"]))
    return task


async def _triage_result(c, run, result, *, settings=None) -> None:
    """chat → reply; start_task → a task from the message; route → hand over to another project (R2.1/R2.2)."""
    project_id, decision = run["project_id"], result.get("decision")
    message = await one(c, "SELECT * FROM core.messages WHERE message_id=%s", (run["input"]["message_id"],))
    chat = {"channel": message["channel"], "chat_id": message["chat_id"], "user_id": message["user_id"]}
    reply = str(result.get("reply") or "").strip()
    if decision == 'ask_staff':
        return await _ask_staff(c, run, result.get('ask_staff') or {})
    if decision == 'staff_gap':
        from assistant_kernel.core import personnel
        draft = result.get('staff_gap') or {}
        clean = {key:personnel._text(draft,key) for key in ('role_id','reason','duties','first_task','acceptance')}
        clean['required_skills'] = draft.get('required_skills', [])
        await enqueue(c, project_id, 'supervisor', 'consult', {'message_id':str(message['message_id']),
            'context_task_id':run['input'].get('context_task_id'), 'staff_gap':clean})
        return
    if decision == "consult":
        await consult(c, project_id, message)
        return
    if run["input"].get("context_task_id"):
        return await _busy_triage_result(c, run, result, message, chat, reply)
    if decision == "chat":
        if not reply:
            raise InvalidResult("chat needs a reply")
        await notify(c, project_id, "pm", reply, chat=chat)
    elif decision == "start_task":
        await _remember_image_context(c, message, result)
        goal = str(result.get("goal") or "").strip() or message["body"].get("text", "")
        kind = "bootstrap" if result.get("task_kind") == "bootstrap" else "delivery"
        if kind == "bootstrap" and "project_management" not in (result.get("_capabilities") or ()):
            raise InvalidResult("only a project with the project_management capability can create projects")
        active = await one(c, "SELECT kind, goal FROM core.tasks WHERE project_id=%s AND state = ANY(%s)",
                           (project_id, list(rules.ACTIVE_STATES)))
        operation = kind == "delivery" and result.get("execution_mode") == "operation" and await operation_enabled(c, project_id)
        if operation:
            task = await _task_from_message(c, project_id, message, goal=goal, execution_mode="operation",
                                            reason=str(result.get("reason") or "").strip() or None)
            await notify(c, project_id, "pm", reply or t("mx.starting", goal=goal[:100]), chat=chat, task_id=task["task_id"])
            await event(c, project_id, "triaged", decision="operation", message_id=message["message_id"])
            return
        if kind == "delivery" and active and active["kind"] == "delivery" \
                and await project_switch(c, project_id, DAILY_OPERATIONS):
            # Another message started a task while this one was being triaged: this is separate work, so it waits
            # behind that task as a "new task?" card instead of being merged into it.
            await _propose_new_task(c, run, {"goal": goal, "message": reply or None}, message["message_id"],
                                    after=active["goal"])
            await event(c, project_id, "triaged", decision="new_work", message_id=message["message_id"])
            return
        if kind == "delivery" and active and active["kind"] == "delivery":
            # Another message started a task while this one was being triaged: it is a supplement to that task.
            await user_input(c, project_id, message)
            await notify(c, project_id, "pm", t("mx.attached"), chat=chat)
            await event(c, project_id, "triaged", decision="attached", message_id=message["message_id"])
            return
        task = await _task_from_message(c, project_id, message, goal=goal, kind=kind,
                                        reason=str(result.get("reason") or "").strip() or None)
        await notify(c, project_id, "pm", reply or t("mx.starting", goal=goal[:100]), chat=chat,
                     task_id=task["task_id"])
    elif decision == "route":
        if message["body"].get("handoff_from"):
            await notify(c, project_id, "pm", reply or t("mx.handoff_no_forward"), chat=chat)
            await event(c, project_id, "triaged", decision="handoff_not_forwarded", message_id=message["message_id"])
            return
        is_cos = await _is_chief_of_staff(c, project_id)
        if not isinstance(result.get("route"), dict) or (not is_cos and "routing" not in (result.get("_capabilities") or ())):
            raise InvalidResult("route needs the routing capability and a route object")
        if message["body"].get("images") or (result["route"].get("requires_images") and result.get("_input_images")):
            await notify(c, project_id, "pm", t("gw.image_route"), chat=chat)
        elif is_cos:
            if not await _queue_handoff(c, run, message, result["route"], reply or t("mx.routed"), settings=settings):
                reply = t("mx.handoff_disabled")
            await notify(c, project_id, "pm", reply or t("mx.handoff_review"), chat=chat)
        else:
            handoff = await _route(c, project_id, message, result["route"])
            await notify(c, project_id, "pm", reply or t("mx.routed"), chat=chat,
                         link_message=str(handoff))
    else:
        raise InvalidResult(f"unsupported triage decision {decision!r}")
    await event(c, project_id, "triaged", decision=decision, message_id=message["message_id"])


BUSY_DECISIONS = ("chat", "supplement", "new_work")


async def _busy_triage_result(c, run, result, message, chat, reply: str) -> None:
    """A message triaged while the project's task was busy (daily operations): chat → answered and left alone;
    supplement → input of that task; new_work → a "new task?" card that queues behind it. When that task is no
    longer the active one, the message is routed again by the project's current state (never attached to a task that
    has ended)."""
    project_id, decision = run["project_id"], result.get("decision")
    if decision not in BUSY_DECISIONS:
        raise InvalidResult(f"with a busy task triage decides {'/'.join(BUSY_DECISIONS)}, not {decision!r}")
    if decision == "chat":
        if not reply:
            raise InvalidResult("chat needs a reply")
        await notify(c, project_id, "pm", reply, chat=chat)
        await event(c, project_id, "triaged", decision=decision, message_id=message["message_id"])
        return
    proposal = result.get("propose_new_task") if isinstance(result.get("propose_new_task"), dict) else \
        {"goal": result.get("goal"), "message": reply or None}
    if decision == "new_work" and not str(proposal.get("goal") or "").strip():
        raise InvalidResult("new_work needs a goal")
    active = await one(c, "SELECT * FROM core.tasks WHERE project_id=%s AND state = ANY(%s) FOR UPDATE",
                       (project_id, list(rules.ACTIVE_STATES)))
    if message["task_id"] is not None or not active or str(active["task_id"]) != run["input"]["context_task_id"]:
        await event(c, project_id, "triaged", decision="rerouted", message_id=message["message_id"])
        if message["task_id"] is None:
            await user_input(c, project_id, message)
        return
    if decision == "supplement":
        await _attach(c, project_id, message, active, late=True)
        await notify(c, project_id, "pm", reply or t("mx.attached"), chat=chat, task_id=active["task_id"])
    elif result.get("execution_mode") == "operation" and await operation_enabled(c, project_id):
        task = await _task_from_message(c, project_id, message, goal=proposal["goal"], execution_mode="operation")
        await notify(c, project_id, "pm", reply or t("mx.starting", goal=proposal["goal"][:100]), chat=chat, task_id=task["task_id"])
    else:
        await _propose_new_task(c, run, proposal, message["message_id"], after=active["goal"])
        if reply:
            await notify(c, project_id, "pm", reply, chat=chat)
    await event(c, project_id, "triaged", decision=decision, message_id=message["message_id"])


async def _is_chief_of_staff(c, project_id: str) -> bool:
    row = await one(c, "SELECT kind FROM core.projects WHERE project_id=%s", (project_id,))
    return bool(row and row["kind"] == "chief_of_staff")


async def _route_target(c, source: str, route: dict[str, Any]) -> tuple[str, str, str]:
    """Validate a route and return target, role and the bounded handoff note."""
    target = str(route.get("project_id") or "").strip()
    target_role = str(route.get("target_role") or "supervisor").strip().lower()
    handoff = str(route.get("handoff") or "").strip()
    if target_role not in ("pm", "supervisor"):
        raise InvalidResult("route target_role must be pm or supervisor")
    source_kind = (await one(c, "SELECT kind FROM core.projects WHERE project_id=%s", (source,)) or {}).get("kind")
    if source_kind != "chief_of_staff" and target_role != "supervisor":
        raise InvalidResult("only Chief of Staff may choose a PM as the handoff target")
    target_kind = "business", "chief_of_staff"
    if source_kind == "chief_of_staff":
        target_kind = target_kind + ("kernel",)
    known = await one(c, """SELECT 1 FROM core.projects p JOIN core.project_lifecycle l USING(project_id)
        WHERE p.project_id=%s AND p.status='active' AND p.kind = ANY(%s)
          AND l.lifecycle_state='ready'""", (target, list(target_kind)))
    if not handoff or len(handoff) > 6000 or target == source or not known:
        raise InvalidResult(f"route needs another ready project and a handoff note (got {target!r})")
    return target, target_role, handoff


async def _can_submit_handoff(c, project_id, settings) -> bool:
    from assistant_kernel.core.executors.common import capabilities
    return bool(settings and await _is_chief_of_staff(c, project_id) and "routing" in capabilities(settings, project_id))


async def _queue_handoff(c, run, message: dict[str, Any], route: dict[str, Any], reply: str, *, settings) -> bool:
    """Return whether the source has an actionable handoff approval."""
    if not await _can_submit_handoff(c, run["project_id"], settings):
        return False
    if message["body"].get("images"):
        raise InvalidResult("image requests must be resent in the destination channel")
    target, target_role, handoff = await _route_target(c, run["project_id"], route)
    source_id = str(message["message_id"])
    card = await cards.open_card(c, run["project_id"])
    for item in (card or {}).get("items", []):
        content = item["content"]
        data = content.get("data") or {}
        if (content.get("decision") == "handoff" and data.get("source_message_id") == source_id
                and data.get("project_id") == target):
            if (data.get("target_role"), data.get("reason"), data.get("handoff")) == (target_role, str(route.get("reason") or reply).strip(), handoff):
                return True
            await cards.take_item(c, run["project_id"], item["item_id"])
    await cards.add_item(c, run["project_id"], cards.new_item(
        target_kind="consultation", target_id=str(run["run_id"]), kind="decision", origin="supervisor",
        content={"decision": "handoff", "message": t("mx.handoff_review"),
                 "actions": list(DECISION_ACTIONS["handoff"]),
                 "data": {"project_id": target, "target_role": target_role, "handoff": handoff,
                          "reason": str(route.get("reason") or reply).strip(),
                          "source_message_id": source_id, "reply": reply}}))
    return True


async def _route(c, source: str, message: dict[str, Any], route: dict[str, Any], *, approved=False):
    """Hand one explicit request to a target role; the target keeps task ownership."""
    if not approved and await _is_chief_of_staff(c, source):
        raise InvalidResult("CoS handoff requires approval, not legacy routing")
    if message["body"].get("images"):
        raise InvalidResult("image requests must be resent in the destination channel")
    if message["body"].get("handoff_from"):
        raise InvalidResult("a handoff recipient cannot forward the request")
    target, target_role, handoff = await _route_target(c, source, route)
    inbound = await one(
        c, """INSERT INTO core.messages(project_id, channel, user_id, direction, role, body)
              VALUES (%s, 'kernel', %s, 'inbound', %s, %s) RETURNING *""",
        (target, message["user_id"], target_role, Jsonb({"text": handoff, "handoff_from": source,
                                                          "source_message_id": str(message["message_id"]),
                                                          "initial_prompt": True})))
    note = await notify(c, target, target_role, t("mx.handoff", source=source, handoff=handoff))
    if target_role == "supervisor":
        await consult(c, target, inbound)
    else:
        await user_input(c, target, inbound)
    await event(c, source, "routed", target=target, target_role=target_role,
                message_id=message["message_id"], initial_prompt=True, one_time=True)
    return note


URGENT_FAILURES = 3   # consecutive failures of a job that make its observation urgent (supervisor-observe.md)
OBSERVATION_ENDS = ("observation_reviewed", "observation_proposed", "observation_task", "observation_closed",
                    "observation_skipped", "observation_coalesced", "observation_failed")


def observation_level(status: str, failures_before: int, spec: dict[str, Any], stale: bool = False) -> str:
    """Deterministic level of a job result: info is only recorded; review and urgent get a bounded Supervisor review
    when daily operations is on. Unknown results always need a person."""
    if stale or status == "succeeded":
        return "info"
    if status == "unknown":
        return "review"
    if spec.get("notify", "supervisor") == "none":
        return "info"
    if failures_before + 1 >= URGENT_FAILURES:
        return "urgent"
    return "review" if failures_before == 0 else "info"


async def _job_observation(c, run, job_id: str, level: str, **payload: Any) -> None:
    """Record a job result (job_result event) and, in the same transaction, queue its review when needed: one open
    review per job at a time (a later one is coalesced), so no separate recovery scan is needed."""
    row = await one(c, """INSERT INTO core.task_events(project_id, run_id, kind, payload)
                          VALUES (%s, %s, 'job_result', %s) RETURNING event_id""",
                    (run["project_id"], run["run_id"], Jsonb({"job_id": job_id, "level": level, **payload})))
    if level == "info" or not await project_switch(c, run["project_id"], DAILY_OPERATIONS):
        return
    event_id = str(row["event_id"])
    open_review = await one(c, """SELECT 1 FROM core.runs WHERE project_id=%s AND run_type='supervisor'
        AND purpose='observe' AND status IN ('queued','running','reconciling') AND input->>'job_id'=%s LIMIT 1""",
                            (run["project_id"], job_id))
    open_card = any(i["content"].get("decision") == "new_task" and (i["content"].get("data") or {}).get("job_id") == job_id
                    for i in ((await cards.open_card(c, run["project_id"])) or {}).get("items", []))
    if open_review or open_card:
        await event(c, run["project_id"], "observation_coalesced", event_id=event_id, job_id=job_id)
        return
    await enqueue(c, run["project_id"], "supervisor", "observe", {"event_id": event_id, "job_id": job_id})


async def _job_result(c, run, result) -> bool | None:
    """A scheduled job finished: persist its result as an operational observation and notify its receivers."""
    job_id, spec = run["input"]["job_id"], run["input"]["spec"]
    job = await one(c, "SELECT failures, status, spec FROM core.jobs WHERE project_id=%s AND job_id=%s",
                    (run["project_id"], job_id))
    summary = str(result.get("summary") or "")[:500]
    stale = _job_superseded(job, spec)
    if spec.get('type') == 'agent' and result.get('outcome') == 'needs_pm':
        pid, rid = run['project_id'], str(run['run_id'])
        question = result['question']
        stage = 'superseded' if stale else 'awaiting_answer'
        await c.execute("""UPDATE core.runs SET status='handed_off', result=result || %s
                           WHERE run_id=%s""", (Jsonb({'handoff_state': stage}), rid))
        await _job_observation(c, run, job_id, 'info', status='handed_off', handoff_state=stage,
                               planned_at=run['input']['planned_at'], summary=question[:500], attempt=run['attempt'])
        if stale:
            return False
        await c.execute("""UPDATE core.jobs SET last_at=now(), last_status='handed_off', last_message=%s
                           WHERE project_id=%s AND job_id=%s""", (question[:500], pid, job_id))
        await cards.add_item(c, pid, cards.new_item(target_kind='consultation', target_id=rid, kind='questions',
            origin='supervisor', deliver_to='supervisor', content={'product_run': rid,
            'message': t('mx.product_question', job=job_id, planned=run['input']['planned_at']),
            'questions': [{'id': 'decision', 'text': question, 'required': True,
                           **({'credential': result['credential_request']} if result.get('credential_request') else {})}]}))
        return
    await _job_observation(c, run, job_id, "info", status="succeeded", summary=summary,
                           log=str(result.get("log") or "")[:500], planned_at=run["input"].get("planned_at"),
                           manual=bool(run["input"].get("manual")), attempt=run["attempt"],
                           **({"stale": True} if stale else {}))
    if stale:   # a run of a retired or since-changed job: recorded, but it says nothing about the current job
        return False
    await c.execute("""UPDATE core.jobs SET last_at=now(), last_status='succeeded', last_message=%s, failures=0
                       WHERE project_id=%s AND job_id=%s""",
                    (summary, run["project_id"], job_id))
    if job and job["failures"] and spec.get("notify", "supervisor") != "none":
        await notify(c, run["project_id"], spec.get("notify", "supervisor"), t("mx.job_recovered",
                                                                                 job=job_id))
    post = spec.get("post_result")
    if spec.get("type") == "agent" and post in ("pm", "supervisor") and result.get("summary"):
        await notify(c, run["project_id"], post, f"📋 {job_id}: {str(result['summary'])[:1800]}")


async def _observe_result(c, run, result) -> None:
    """Supervisor's bounded review of one job observation: note it, or propose a follow-up task the user decides on.
    It never runs anything itself; the event is re-read here (this project, a job result) and the switch re-checked."""
    project_id, event_id = run["project_id"], str(run["input"].get("event_id") or "")
    observed = await one(c, """SELECT payload FROM core.task_events
                               WHERE event_id=%s::bigint AND project_id=%s AND kind='job_result'""",
                         (event_id, project_id)) if event_id.isdigit() else None
    job_id = (observed or {}).get("payload", {}).get("job_id")
    decision, reply = result.get("decision"), str(result.get("reply") or "").strip()
    if decision == "skipped" or observed is None or not await project_switch(c, project_id, DAILY_OPERATIONS):
        await event(c, project_id, "observation_skipped", run_id=run["run_id"], event_id=event_id, job_id=job_id,
                    reason="not found" if observed is None else "daily operations off" if decision != "skipped"
                    else str(result.get("reason") or "skipped")[:200])
        return
    if decision == "note":
        if not reply:
            raise InvalidResult("a noted observation needs a reply")
        await notify(c, project_id, "supervisor", reply)
        await event(c, project_id, "observation_reviewed", run_id=run["run_id"], event_id=event_id, job_id=job_id)
    elif decision == "propose_task":
        await _propose_new_task(c, run, result.get("propose_new_task"), None,
                                source_ref=f"observation:{event_id}", job_id=job_id)
        if reply:
            await notify(c, project_id, "supervisor", reply)
        await event(c, project_id, "observation_proposed", run_id=run["run_id"], event_id=event_id, job_id=job_id)
    else:
        raise InvalidResult(f"an observation review decides note or propose_task, not {decision!r}")


def _job_superseded(job: dict[str, Any] | None, spec: dict[str, Any]) -> bool:
    """The job this run belonged to was retired or its spec changed after the run was queued."""
    return job is None or job["status"] == "retired" or job["spec"] != spec


async def _job_exhausted(c, run) -> None:
    job_id, spec = run["input"]["job_id"], run["input"]["spec"]
    error = run.get("error") or {}
    reason = str(error.get("message", ""))[:300]
    # Lost lease of a job that may have side effects: whether its work took effect is unknown (not retried).
    status = "unknown" if error.get("type") == "result_unknown" else "failed"
    job = await one(c, "SELECT status, spec, failures FROM core.jobs WHERE project_id=%s AND job_id=%s",
                    (run["project_id"], job_id))
    stale = _job_superseded(job, spec)
    level = observation_level(status, (job or {}).get("failures") or 0, spec, stale)
    await _job_observation(c, run, job_id, level, status=status, error=reason,
                           planned_at=run["input"].get("planned_at"), manual=bool(run["input"].get("manual")),
                           attempt=run["attempt"], **({"stale": True} if stale else {}))
    if stale:
        return
    await c.execute("""UPDATE core.jobs SET last_at=now(), last_status=%s, last_message=%s, failures=failures+1
                       WHERE project_id=%s AND job_id=%s""", (status, reason, run["project_id"], job_id))
    if spec.get("notify", "supervisor") != "none" or status == "unknown":   # unknown always needs a person
        await notify(c, run["project_id"], "supervisor" if spec.get("notify", "supervisor") == "none"
                     else spec.get("notify", "supervisor"),
                     t("mx.job_unknown", job=job_id) if status == "unknown"
                     else t("mx.job_failed", job=job_id, attempts=run["attempt"], reason=reason))


async def _triage_exhausted(c, run, reason: str) -> None:
    """Triage failed for good. A message triaged against a busy task that is still active becomes its input (what
    happened before daily operations); otherwise the user is told to send it again."""
    context = run["input"].get("context_task_id")
    if context:
        active = await one(c, "SELECT * FROM core.tasks WHERE project_id=%s AND state = ANY(%s) FOR UPDATE",
                           (run["project_id"], list(rules.ACTIVE_STATES)))
        message = await one(c, "SELECT * FROM core.messages WHERE message_id=%s", (run["input"]["message_id"],))
        if active and active["state"] != "awaiting_user" and str(active["task_id"]) == context and message and message["task_id"] is None:
            await _attach(c, run["project_id"], message, active, late=True)
            await notify(c, run["project_id"], "pm", t("mx.triage_attached", reason=reason), task_id=active["task_id"])
            return
    await notify(c, run["project_id"], "pm", t("mx.triage_failed", reason=reason))


async def on_exhausted(c, run: dict[str, Any]) -> None:
    """A run failed after all retries: give the user a way forward instead of getting stuck."""
    if run['run_type'] == 'role_turn' and run['purpose'] == 'first_assignment':
        await notify(c, run['project_id'], 'pm', f"岗位 {run['input']['role_id']} 的首项工作需要跟进。",
                     decision_id=run['input']['decision_id'], source_run=str(run['run_id']))
        return
    if run['run_type'] == 'role_turn' and run['purpose'] in ('consult','new_question'):
        evidence = {'role_id': run['input']['role_id'], 'outcome': 'unavailable'}
        if run.get('task_id'):
            await _return_staff_check(c, run, evidence)
            return
        await enqueue(c, run['project_id'], 'supervisor', 'consult', {**run['input']['source'], 'consulted_role': evidence})
        return
    if run["run_type"] == "bootstrap":
        project_id = str((run.get("input") or {}).get("spec", {}).get("project_id") or "")
        if project_id:
            await c.execute("""UPDATE core.project_lifecycle SET lifecycle_state='failed', updated_at=now()
                WHERE project_id=%s AND lifecycle_state='pending'""", (project_id,))
        # Continue through the existing task recovery below so the user gets a card.
    if run["run_type"] == "job":
        return await _job_exhausted(c, run)
    if run["purpose"] in ("review_input", "consult", "observe") or run["run_type"] == "triage":
        await event(c, run["project_id"], "side_run_failed", task_id=run["task_id"], run_id=run["run_id"])
        reason = str((run.get("error") or {}).get("message", ""))[:200]
        if run["purpose"] == "consult":   # tell the user instead of failing silently
            await notify(c, run["project_id"], "supervisor", t("mx.consult_failed", reason=reason))
        elif run["purpose"] == "review_input":   # the card is unchanged and still answerable
            await notify(c, run["project_id"], "pm", t("mx.review_input_failed", reason=reason),
                         task_id=run["task_id"])
        elif run["purpose"] == "observe":   # the observation stays recorded; the next one is reviewed again
            job_id = run["input"].get("job_id")
            await event(c, run["project_id"], "observation_failed", run_id=run["run_id"],
                        event_id=run["input"].get("event_id"), job_id=job_id)
            await notify(c, run["project_id"], "supervisor", t("mx.observe_failed", job=job_id, reason=reason))
        elif run["run_type"] == "triage":
            await _triage_exhausted(c, run, reason)
        return
    task = await load_task(c, run["task_id"])
    if not is_cursor(task, run):
        return
    if run["run_type"] == "supervisor" and run["input"].get("reason") == "pm_questions":
        await to_awaiting(c, task, _raw_pm_questions(task, run["input"]["pm_questions"]))
    elif run["run_type"] == "publish":
        await to_awaiting(c, task, _decision(task, "reconcile", t("mx.publish_broken")))
    else:
        await to_awaiting(c, task, _decision(
            task, "run_failed", t("mx.run_failed", run_type=run["run_type"],
                                   error=(run.get("error") or {}).get("message", "")),
            run_type=run["run_type"], run_input=run["input"]))


# ---------------------------------------------------------------- card actions

async def on_action(c, project_id: str, item_id: str, action: str, values: dict[str, Any],
                    source_message_id=None, *, settings=None) -> dict[str, Any]:
    card, item = await cards.take_item(c, project_id, item_id)
    if item["target"]["kind"] == "project_access_request":
        from assistant_kernel.core.project_access import ProjectAccessService
        if settings is None:
            raise PermissionError("project access settings are required")
        ProjectAccessService(settings).require_enabled()
    receipt = action == "revise" and cards.waits_for_external_receipt(item)
    if receipt and not str(values.get("text") or "").strip():
        raise ValueError(t("gw.receipt_empty"))
    # Feedback for weekly evolution: what was shown, what the user did and what they wrote.
    await event(c, project_id, "card_action", interaction_id=card["interaction_id"],
                task_id=item["target"]["id"] if item["target"]["kind"] == "task" else None,
                item_id=item_id, action=action, item_kind=item["kind"], origin=item["origin"],
                **({"external_receipt": True} if receipt else {}),
                message=str(item["content"].get("message", ""))[:300], text=str(values.get("text", ""))[:4000],
                answers=values.get("answers"),
                # questions with their answers, in the question's own words (state ledger, system map O1)
                qa=[{"id": q.get("id"), "text": q.get("text"), "answer": (values.get("answers") or {}).get(q.get("id"))}
                    for q in item["content"].get("questions") or [] if isinstance(q, dict)])
    if action in ("submit", "revise"):
        status = t("done.external_receipt") if receipt else t("done." + action)
        lines = [t("card.history_receipt", item=item_id, status=status)]
        if action == "submit":
            answers = values.get("answers") or {}
            for question in item["content"].get("questions") or []:
                answer = answers.get(question["id"])
                if answer is not None:
                    shown = t("card.history_credential") if question.get("credential") or question.get("model_setup") \
                        else str(answer)
                    lines.append(f"{question['text']}\n{shown}")
        elif values.get("text"):
            lines.append(values["text"])
        await notify(c, project_id, "supervisor", "\n\n".join(lines))
    if item["target"]["kind"] in ("consultation", "project_access_request"):
        return await _consultation_action(c, project_id, item, action, source_message_id, settings=settings, values=values)
    task = await load_task(c, item["target"]["id"])
    if not task or task["state"] != "awaiting_user":
        raise cards.StaleItem("the task is no longer waiting for this item")
    from assistant_kernel.core.executors.delivery import require_publication_stopped
    await require_publication_stopped(c, settings, task)
    await cards.clear_task_extras(c, project_id, task["task_id"])
    handler = {"questions": _questions_action, "next_step": _next_step_action, "decision": _decision_action}
    if item["kind"] == "decision":
        return await _decision_action(c, task, item, action, values, source_message_id, settings=settings)
    if item["kind"] == "next_step":
        return await _next_step_action(c, task, item, action, values, source_message_id, settings=settings)
    result = await handler[item["kind"]](c, task, item, action, values, source_message_id)
    return {**result, "external_receipt": True} if receipt else result


async def _questions_action(c, task, item, action, values, source_message_id):
    if action == "stop":
        return await close(c, task, "cancelled", "stopped_by_user")
    if action == "revise":
        # The user would rather say something else than answer: Supervisor re-plans with it.
        if not values.get("text"):
            raise ValueError("please write what you would like instead")
        return await to_supervising(c, task, "revise", text=values["text"],
                                    unanswered=([item['content']['message']] if item['content'].get('wait_for_receipt')
                                                else [q['text'] for q in item['content']['questions']]),
                                    pm_questions_dropped=bool(item["content"].get("pm_questions")))
    if action != "submit":
        raise ValueError("questions accept submit, revise or stop")
    answers = values.get("answers") or {}
    waiting = item['content'].get('wait_for_receipt')
    requirement = item['content'].get('receipt_requirement') or {}
    if waiting and requirement.get('kind') != 'candidate_validation':
        raise ValueError('Use revise to supply external evidence or change scope for this wait.')
    missing = [q["id"] for q in item["content"]["questions"] if q.get("required", True) and not answers.get(q["id"])]
    if missing:
        raise ValueError(f"required questions unanswered: {', '.join(missing)}")
    if waiting:
        bundle = requirement.get('bundle_sha')
        docs = task['documents']
        validation = docs.get('validation') or {}
        if (not bundle or bundle != (docs.get('implementation_report') or {}).get('bundle_sha')
                or validation.get('bundle_sha') != bundle or validation.get('passed') is not True):
            raise ValueError('Current candidate lacks the required passed validation.')
        evidence = await one(c, '''SELECT run_id FROM core.runs WHERE run_id::text=%s
            AND project_id=%s AND task_id=%s AND run_type='validation' AND status='succeeded'
            AND ended_at IS NOT NULL AND input->>'bundle_sha'=%s AND result @> '{"passed":true}'::jsonb''',
            (str(answers.get('receipt_run', '')).strip(), task['project_id'], task['task_id'], bundle))
        if not evidence:
            raise ValueError('A passing validation run for this task and candidate is required.')
    payload = {"questions": item["content"]["questions"], "answers": answers,
               "note": values.get("text", ""), "source_message_id": _str(source_message_id)}
    if operations.active(task) and any(q["id"] == "operation_limit" for q in item["content"]["questions"]):
        task = await _update(c, task, documents={**task["documents"], "operation_budget_start": task["turn_count"]})
    if item["deliver_to"] == "pm":
        payload.update(pm_questions=item["content"].get("pm_questions"), suggested=item["content"].get("suggested"))
        return await to_pm(c, task, {"kind": "answers", **payload})
    return await to_supervising(c, task, "answers", **payload)


def _model_gate(settings, task, target: str) -> str | None:
    """The Model plan gate at the moment the user acts (vendor setup may have changed since the card was shown)."""
    if settings is None:
        return None
    from assistant_kernel.core import model_plan
    return model_plan.gate_errors(settings, task, [target]).get(target)


async def _next_step_action(c, task, item, action, values, source_message_id, *, settings=None):
    content = item["content"]
    if action == "revise":
        if not values.get("text"):
            raise ValueError("revise needs the requested change")
        return await to_supervising(c, task, "revise", text=values["text"], instruction=content["instruction"],
                                    inferred_intent=content.get("inferred_intent") or [])
    if action == "stop":
        return await close(c, task, "cancelled", "stopped_by_user")
    if action != "execute":
        raise ValueError("next_step accepts execute, revise or stop")
    if content.get("operation_authority"):
        if content["operation_authority"] != operations.authority(task):
            raise cards.StaleItem("the operation brief changed after this card was shown")
        task = await _update(c, task, documents={**task["documents"],
                            "operation_authority": content["operation_authority"]})
    escalation = operations.active(task) and content["target_stage"] == "requirements"
    if escalation and (task["stage"] != "operate" or content.get("track") != "full"):
        raise cards.StaleItem("operation escalation requires the current operate stage and full track")
    if operations.active(task) and not escalation:
        task = await _update(c, task, documents={**task["documents"], "operation_budget_start": task["turn_count"]})
    approvals = dict(task["approvals"])
    for kind in content["approve"]:
        sha = rules.doc_sha(task, rules.DOCUMENT_FOR_APPROVAL[kind])
        if sha != content["doc_shas"][kind]:
            raise cards.StaleItem(f"the {kind} document changed after this card was shown")
        approvals[kind] = {"doc_sha": sha, "message_id": _str(source_message_id)}
        if kind == "design":
            approvals[kind]["based_on_requirements_sha"] = rules.doc_sha(task, "task_contract")
    track = content.get("track") or task["track"]
    error = rules.move_error({**task, "approvals": approvals, "track": track}, content["target_stage"])
    if error:
        raise cards.StaleItem(error)
    error = _model_gate(settings, {**task, "track": track}, content["target_stage"])
    if error:
        # The card stays usable (rollback), like an unapproved release: configure the vendor or revise the step.
        raise ValueError(t("mx.model_gate", error=error))
    task = await _update(c, task, approvals=approvals, track=track,
                         **({"execution_mode": "standard"} if escalation else {}))
    assignment = content.get('role_assignment')
    if assignment:
        registered = await one(c, '''SELECT r.role_id,r.config_sha256,b.generation FROM core.pilot_roles r
            JOIN core.pilot_threads b USING(project_id) WHERE r.project_id=%s AND r.role_id=%s AND r.active
            AND b.dispatch_mode='team' AND b.role_delivery AND NOT b.paused''', (task['project_id'], assignment['role_id']))
        if (not registered or dict(registered) != assignment or content['target_stage'] != 'build'
                or not operations.authorized(task) or not operations.within_budget(task)):
            raise cards.StaleItem('role or approved operation scope changed')
        from assistant_kernel.core.executors.delivery import role_target_inputs
        files = await asyncio.to_thread(role_target_inputs, settings, task)
        assignment = {**assignment, 'files': files}
    known_inputs = [str(message['message_id']) for message in await pending_inputs(c, task['task_id'])]
    result = await to_pm(c, task, {"kind": "instruction", "instruction": content["instruction"],
                                   **({'role_assignment': {**assignment, 'card': item['item_id'],
                                       'authority': content['operation_authority'], 'known_inputs': content['role_inputs']}} if assignment else {}),
                                   "known_inputs": known_inputs,
                                   "inferred_intent": content.get("inferred_intent") or [],
                                   "note": values.get("text", "")}, stage=content["target_stage"])
    text = t("card.history_instruction", task=task["task_id"], stage=i18n.stage_name(content["target_stage"]),
             item=item["item_id"], instruction=content["instruction"])
    if content.get("inferred_intent"):
        text += "\n\n" + t("card.inferred") + "\n" + "\n".join(
            f"- {inference['text']}" + (t("card.basis", basis=inference["basis"]) if inference.get("basis") else "")
            for inference in content["inferred_intent"])
    if values.get("text"):
        text += "\n\n" + values["text"]
    displayed = await one(c, """SELECT display->'messages'->%s AS reference FROM core.interactions
        WHERE project_id=%s AND display->'messages' ? %s ORDER BY created_at DESC LIMIT 1""",
        (item["item_id"], task["project_id"], item["item_id"]))
    reference = (displayed or {}).get("reference")
    await notify(c, task["project_id"], "pm", text, task_id=task["task_id"],
                 **({"card_reference": {key: reference[key] for key in ("channel_id", "message_id")}}
                    if reference else {}))
    return result


async def _decision_action(c, task, item, action, values, source_message_id, *, settings=None):
    decision, data = item["content"]["decision"], item["content"]["data"]
    if decision == 'personnel':
        from assistant_kernel.core import personnel
        await personnel.decide(c,settings,task['project_id'],item,action,source_message_id)
        await to_pm(c, task, {'instruction': 'Resume the original work after the staffing decision.',
            'personnel_action': action, 'first_task': item['content']['data'].get('first_task') if action == 'approve' else None})
        return {'task_id': task['task_id']}
    if action not in DECISION_ACTIONS[decision]:
        raise ValueError(f"{decision} accepts {DECISION_ACTIONS[decision]}")
    note = values.get("text", "")
    if decision == "release":
        if action == "reject":
            return await to_supervising(c, task, "release_rejected", text=note)
        if task.get("kind", "delivery") == "delivery" and task.get("track") != "quick":
            error = rules.review_error(task)
            if error or rules.doc_sha(task, "review_report") != data["review_sha"] or rules.validated_bundle(task) != data["bundle_sha"]:
                # Keep this current card (transaction rollback), including its usable reject button.
                # StaleItem would incorrectly tell the user that a replacement card already exists.
                pid = task["project_id"]
                recovery = t("mx.recovery_review" if task["stage"] == "review" else "mx.recovery_release")
                raise ValueError(t("mx.release_not_approved", error=error or t("mx.release_ref_stale"),
                                    recovery=recovery))
        if rules.validated_bundle(task) != data["bundle_sha"] or rules.doc_sha(task, "review_report") != data["review_sha"]:
            raise cards.StaleItem("the reviewed bundle changed after this card was shown")
        error = _model_gate(settings, task, "release")
        if error:   # keep the card (rollback); the reject button stays usable
            raise ValueError(t("mx.model_gate", error=error))
        approvals = {**task["approvals"], "release": {"bundle_sha": data["bundle_sha"], "review_sha": data["review_sha"],
                                                      "message_id": _str(source_message_id)}}
        if settings is not None:
            from assistant_kernel.core.model_plan import release_bindings
            approvals["release"]["model_bindings"] = release_bindings(settings, task)
        return await to_publishing(c, await _update(c, task, approvals=approvals))
    if decision in ("complete", "cancel"):
        if action == "reject":
            return await to_supervising(c, task, f"{decision}_rejected", text=note)
        return await close(c, task, "completed" if decision == "complete" else "cancelled", f"user_{decision}")
    if decision == "followups":
        if action == "reject":
            return await to_supervising(c, task, "followups_rejected", text=note)
        for number, followup in enumerate(_followups(data["tasks"])):
            ref = f"review:{str(task['task_id'])[:8]}:{followup['ref']}" if followup.get("ref") else None
            await create_task(c, task["project_id"], goal=followup["goal"], reason=followup["reason"] or None,
                              origin="evolution" if task["kind"] == "evolution" else "supervisor", source_ref=ref,
                              parent_task_id=task["task_id"], idempotency_key=f"followup:{item['item_id']}:{number}")
        return await close(c, task, "completed", "followups_queued")
    if decision == "grant":
        if action == "reject":
            return await to_supervising(c, task, "grant_rejected", text=note)
        await grant_directory(c, task["project_id"], data["directory"], reason=note or data["directory"]["purpose"],
                              source="supervisor", approval_message_id=_str(source_message_id))
        return await to_supervising(c, task, "grant_approved", text=note)
    if decision == "project_task":
        if action == "reject":
            return await to_supervising(c, task, "project_task_rejected", text=note)
        await create_task(c, task["project_id"], goal=data["goal"], reason=data.get("reason") or None, kind="bootstrap",
                          origin="supervisor", parent_task_id=task["task_id"], idempotency_key=f"project-task:{item['item_id']}")
        return await close(c, task, "completed", "converted_to_project_task")
    if decision == "create_project":
        if action == "reject":
            return await to_supervising(c, task, "create_project_rejected", text=note)
        if rules.doc_sha(task, "task_contract") != data["doc_sha"]:
            raise cards.StaleItem("the charter changed after this card was shown")
        project_id = data["spec"]["project_id"]
        exists = await one(c, "SELECT 1 FROM core.projects WHERE project_id=%s", (project_id,))
        if exists:
            raise ValueError(f"project {project_id} already exists")
        spec = dict(data["spec"])
        if settings is not None:
            from assistant_kernel.core.project_access import normalize_envelope, validate_specific_targets
            ready_targets = await all_rows(c, """SELECT p.project_id FROM core.projects p
                JOIN core.project_lifecycle l USING (project_id)
                WHERE p.status='active' AND p.kind='business' AND l.lifecycle_state='ready'
                  AND p.project_id <> %s ORDER BY p.project_id""", (project_id,))
            frozen = [str(row["project_id"]) for row in ready_targets]
            policy, _ = normalize_envelope(spec.get("project_access") or {},
                                           source_project_id=project_id, frozen_targets=frozen)
            await validate_specific_targets(c, policy)
            spec["project_access"] = policy
            project_kind = rules.project_spec({**spec, "capabilities": [
                cap for cap in spec.get("capabilities", []) if cap != "git_delivery"]})["project_kind"]
            await c.execute("""INSERT INTO core.projects(project_id, kind, settings)
                VALUES (%s, %s, %s)""", (project_id, project_kind,
                    Jsonb({"display_name": spec["display_name"], "purpose": spec["purpose"],
                           "daily_operations": True,
                           **({"git_push": False} if project_kind == "chief_of_staff" else {})})))
            await c.execute("""INSERT INTO core.project_lifecycle
                (project_id, lifecycle_state, registration_origin, metadata)
                VALUES (%s, 'pending', 'bootstrap', %s)""", (project_id, Jsonb({"source_task_id": str(task["task_id"])})))
        # Approving the creation approves the charter and its frozen project-level read policy.
        approvals = {**task["approvals"], "requirements": {"doc_sha": data["doc_sha"],
                                                           "message_id": _str(source_message_id)}}
        task = await _update(c, task, approvals=approvals)
        return await to_bootstrapping(c, task, {**spec, "charter": task["documents"]["task_contract"],
                                                "brief": task["documents"].get("domain_brief"),
                                                "user_id": await _source_user(c, task),
                                                "source_project": task["project_id"], "task_id": str(task["task_id"])})
    if decision == "reconcile":
        if action == "published":
            import asyncio
            from assistant_kernel.core.executors.delivery import reconcile_publication
            run = await one(c, "SELECT * FROM core.runs WHERE task_id=%s AND run_type='publish' ORDER BY created_at DESC LIMIT 1",
                            (task["task_id"],))
            result = await asyncio.to_thread(reconcile_publication, settings, task, run)
            return await _finish_publish(c, task, result, "published_after_reconcile", settings=settings, run=run)
        return await to_supervising(c, task, "publish_failed", error="user reported failure")
    if decision == "run_failed":
        if action == "stop":
            return await close(c, task, "cancelled", "stopped_after_failure")
        run_input = data["run_input"]
        if data["run_type"] == "pm_turn":
            return await to_pm(c, task, run_input, stage=run_input["stage"])
        if data["run_type"] == "validation":
            return await to_validating(c, task)
        if data["run_type"] == "bootstrap":
            return await to_bootstrapping(c, task, run_input["spec"])
        return await to_supervising(c, task, **run_input)
    raise ValueError(f"unknown decision {decision}")


def _shared_update(proposal: dict[str, Any]) -> dict[str, str]:
    data = {key: str(proposal.get(key) or "").strip() for key in ("file", "section", "content", "reason", "before")}
    if data["file"] not in SHARED_FILES or not data["section"] or not data["content"]:
        raise InvalidResult(f"propose_shared_update needs file ({', '.join(SHARED_FILES)}), section and content")
    if len(data["content"]) > MAX_SHARED_UPDATE:
        raise InvalidResult("a shared context section must stay short")
    return data


async def _consultation_action(c, project_id, item, action, source_message_id, *, settings=None, values=None):
    if item['kind'] == 'questions' and item['content'].get('product_run'):
        rid = item['content']['product_run']
        run = await one(c, """SELECT input, result FROM core.runs WHERE project_id=%s AND run_id=%s
            AND status='handed_off' AND result->>'handoff_state'='awaiting_answer' FOR UPDATE""", (project_id, rid))
        if not run:
            raise cards.StaleItem('this product run is no longer waiting for an answer')
        update = {'handoff_state': 'stopped', 'answer_message_id': str(source_message_id)}
        if action != 'stop':
            values = values or {}
            answer = (values.get('answers') or {}).get('decision') if action == 'submit' else values.get('text')
            if action not in ('submit', 'revise') or not isinstance(answer, str) or not answer.strip():
                raise ValueError('the product handoff requires a decision')
            data, previous = run['input'], run['result']
            goal = t('mx.product_goal', job=data['job_id'], planned=data['planned_at'], prompt=data['spec']['prompt'],
                     question=previous['question'], progress=previous['progress'], answer=answer,
                     log=previous.get('log') or '', run=rid)
            task = await create_task(c, project_id, goal=goal, origin='supervisor', source_message_id=source_message_id,
                source_ref=f'product-run:{rid}', idempotency_key=f'product-run:{rid}',
                execution_mode='operation' if await operation_enabled(c, project_id) else 'standard')
            update.update(handoff_state='pm_assigned', pm_task_id=str(task['task_id']), answer=answer)
        await c.execute('UPDATE core.runs SET result=result || %s WHERE run_id=%s', (Jsonb(update), rid))
        return {'task_id': update.get('pm_task_id')}
    if item["kind"] == "questions" and item["content"].get("model_setup_only"):
        if action == "stop":
            return {}
        if action not in ("submit", "revise"):
            raise ValueError("model setup questions accept submit, revise or stop")
        answers = (values or {}).get("answers") or {}
        if action == "submit" and any(q.get("required", True) and not answers.get(q["id"])
                                      for q in item["content"]["questions"]):
            raise ValueError("required model setup questions are unanswered")
        active = await one(c, "SELECT task_id FROM core.tasks WHERE project_id=%s AND state = ANY(%s)",
                           (project_id, list(rules.ACTIVE_STATES)))
        await enqueue(c, project_id, "supervisor", "consult", {
            "message_id": str(source_message_id), "context_task_id": str(active["task_id"]) if active else None,
            "model_setup_result": {"questions": item["content"]["questions"], "answers": answers,
                                   "note": (values or {}).get("text", "")}})
        return {}
    data = item["content"]["data"]
    if item['content']['decision'] == 'role_memory':
        from assistant_kernel.core import role_memory
        await role_memory.decide(c, project_id, item, action, source_message_id)
        return {}
    if item['content']['decision'] == 'personnel':
        from assistant_kernel.core import personnel
        await personnel.decide(c,settings,project_id,item,action,source_message_id)
        return {}
    if item["content"]["decision"] not in ("new_task", "shared_update", "grant", "project_access_request", "model_change", "handoff") or action not in ("approve", "reject"):
        raise ValueError("consultation items accept approve or reject")
    if item["content"]["decision"] == "model_change":
        if action == "reject":
            return {}
        from assistant_kernel.core import models, model_gateway
        selected = models.route(settings, data["capability"], profile=data["profile"])
        state = model_gateway.availability(settings, selected)
        if not state["callable"] or (data["capability"] != "agent" and not state["verified"]):
            raise ValueError("target model is no longer verified and callable; previous route remains active")
        receipt = models.bind(settings, project_id, {data["purpose"]: data["profile"]},
                              expected_version=data["expected_version"], receipt="operation:" + str(item["item_id"]))
        await insert_iteration(c, project_id, None, kind="imported", source="supervisor",
                               title=t("mx.model_change_title", purpose=data["purpose"]), reason=data["reason"],
                               changes=[{"type": "model", "target": data["purpose"], "action": "modify",
                                         "before": data["before"], "after": data["profile"]}],
                               facts={"approval_message_id": _str(source_message_id), **receipt})
        await notify(c, project_id, "supervisor", t("mx.model_change_done", purpose=data["purpose"],
                     profile=data["profile"], version=receipt["config_version"]))
        return receipt
    if item["content"]["decision"] == "grant":
        if action == "approve":
            await grant_directory(c, project_id, data["directory"], reason=data["directory"]["purpose"],
                                  approval_message_id=_str(source_message_id))
        return {}
    if item["content"]["decision"] == "project_access_request":
        from assistant_kernel.core.project_access import resolve_request_in_transaction
        request_id = str(data.get("request_id") or "")
        identity = await one(c, "SELECT source_project_id FROM core.project_access_requests WHERE request_id=%s", (request_id,))
        if not identity or identity["source_project_id"] != project_id:
            raise cards.StaleItem("access request does not belong to this project")
        result = await resolve_request_in_transaction(
            c, request_id, "approve" if action == "approve" else "reject",
            approval_ref=_str(source_message_id), reason="user decision")
        await event(c, project_id, "project_access_resolved", request_id=request_id, status=result["status"])
        return {"access_status": result["status"]}
    if item["content"]["decision"] == "handoff":
        data = item["content"]["data"]
        if action == "reject":
            return {}
        source_message = await one(c, "SELECT * FROM core.messages WHERE message_id=%s", (data.get("source_message_id"),))
        if not source_message or source_message["project_id"] != project_id:
            raise cards.StaleItem("the original Chief of Staff request is missing")
        if not await _can_submit_handoff(c, project_id, settings):
            await notify(c, project_id, "supervisor", t("mx.handoff_permission_lost"))
            await event(c, project_id, "handoff_permission_lost", item_id=item["item_id"])
            return {"handoff": "permission_lost"}
        delivered = await one(c, """SELECT 1 FROM core.messages WHERE project_id=%s AND direction='inbound'
            AND body->>'handoff_from'=%s AND body->>'source_message_id'=%s LIMIT 1""",
                              (data["project_id"], project_id, data["source_message_id"]))
        if delivered:
            await notify(c, project_id, "supervisor", t("mx.handoff_already_sent"))
            return {}
        note = await _route(c, project_id, source_message, data, approved=True)
        chat = {"channel": source_message["channel"], "chat_id": source_message["chat_id"],
                "user_id": source_message["user_id"]}
        await notify(c, project_id, source_message["role"],
                     t("mx.handoff_sent", project=data["project_id"], role=data["target_role"]),
                     chat=chat, link_message=str(note))
        await event(c, project_id, "handoff_approved", target=data["project_id"], target_role=data["target_role"],
                    source_message_id=data["source_message_id"])
        return {"handoff": "sent", "target": data["project_id"], "target_role": data["target_role"],
                "link_message": str(note)}
    if item["content"]["decision"] == "shared_update":
        if action == "approve":   # written to the file by vault_sync, outside this transaction
            await event(c, project_id, "shared_update_approved", item_id=item["item_id"], **data)
            await insert_iteration(c, project_id, None, kind="shared_context", source="supervisor",
                                   title=t("mx.shared_title", file=data["file"], section=data["section"]),
                                   reason=data["reason"] or t("mx.no_reason"), significance="major",
                                   changes=[{"type": "shared", "target": f"{data['file']}#{data['section']}",
                                             "action": "modify", "note": data["content"][:400]}],
                                   facts={"approval_message_id": _str(source_message_id)})
        return {}
    observation = data.get("source_ref") if str(data.get("source_ref") or "").startswith("observation:") else None
    if action == "approve":
        task = await create_task(c, project_id, goal=data["goal"], origin="supervisor",
                                 source_message_id=data.get("source_message_id"), source_ref=data.get("source_ref"),
                                 idempotency_key=f"consult-task:{item['item_id']}")
        if observation:
            await event(c, project_id, "observation_task", task_id=task["task_id"],
                        event_id=observation.split(":", 1)[1], job_id=data.get("job_id"))
        return task
    if observation:   # the user declined the follow-up: the observation is closed, nothing runs
        await event(c, project_id, "observation_closed", event_id=observation.split(":", 1)[1],
                    job_id=data.get("job_id"), item_id=item["item_id"])
    return {}


def _str(value) -> str | None:
    return str(value) if value is not None else None


# ---------------------------------------------------------------- user input

DAILY_OPERATIONS = "daily_operations"
# While the active task is in one of these states a PM-channel message is triaged first (daily operations on):
# a progress question is answered, a supplement is attached, separate work becomes a "new task?" card.
BUSY_TRIAGE_STATES = ("pm", "supervising", "validating", "publishing")


async def operation_enabled(c, project_id: str) -> bool:
    row = await one(c, "SELECT settings FROM core.projects WHERE project_id=%s", (project_id,))
    config = (row or {}).get("settings") or {}
    return config.get("daily_operations") is not False and config.get("operation_execution") is True


async def project_switch(c, project_id: str, key: str) -> bool:
    """An operator-owned project switch in core.projects.settings: on only when it is JSON true."""
    row = await one(c, "SELECT settings FROM core.projects WHERE project_id=%s", (project_id,))
    settings = (row or {}).get("settings")
    return isinstance(settings, dict) and settings.get(key) is True


async def user_input(c, project_id: str, message: dict[str, Any], *, triage: bool = True) -> dict[str, Any]:
    """PM-channel text: supplements the active task; when the project is idle, triage decides (R2.1). With daily
    operations on, a message that arrives while the active task is busy is triaged against it first."""
    active = await one(c, "SELECT * FROM core.tasks WHERE project_id=%s AND state = ANY(%s) FOR UPDATE",
                       (project_id, list(rules.ACTIVE_STATES)))
    if active is None:
        if triage:
            run = await enqueue(c, project_id, "triage", "default", {"message_id": str(message["message_id"])})
            return {"action": "triage", "run_id": str(run["run_id"])}
        task = await _task_from_message(c, project_id, message, goal=message["body"].get("text", ""))
        return {"action": "created", "task_id": str(task["task_id"])}
    if triage and ((active["state"] in BUSY_TRIAGE_STATES and await project_switch(c, project_id, DAILY_OPERATIONS))
                   or (active["state"] in (*BUSY_TRIAGE_STATES, "awaiting_user") and await operation_enabled(c, project_id))):
        run = await enqueue(c, project_id, "triage", "default", {"message_id": str(message["message_id"]),
                                                                  "context_task_id": str(active["task_id"])})
        return {"action": "triage", "run_id": str(run["run_id"])}
    return await _attach(c, project_id, message, active)


async def _attach(c, project_id: str, message: dict[str, Any], active: dict[str, Any], *,
                  late: bool = False) -> dict[str, Any]:
    """Make the message input of the active task. `late`: it was triaged first, so it may reach a run that started
    after the message was written; the input_attached event lets that run notice it (_newer_input)."""
    await c.execute("UPDATE core.messages SET task_id=%s WHERE message_id=%s",
                    (active["task_id"], message["message_id"]))
    if late:
        await event(c, project_id, "input_attached", task_id=active["task_id"], message_id=str(message["message_id"]))
    if active["state"] == "awaiting_user":
        await cards.add_supplement(c, project_id, active["task_id"], message["message_id"])
        item = cards.task_item(await cards.open_card(c, project_id), active["task_id"])
        pending = await one(c, """SELECT 1 FROM core.runs WHERE task_id=%s AND purpose='review_input'
                                  AND status IN ('queued','running')""", (active["task_id"],))
        if item and not pending:
            await enqueue(c, project_id, "supervisor", "review_input", {"message_id": str(message["message_id"])},
                          task=active, base={"item_id": item["item_id"]})
    return {"action": "attached", "task_id": str(active["task_id"])}


async def consult(c, project_id: str, message: dict[str, Any]) -> dict[str, Any]:
    """Supervisor-channel text: a read-only consultation that never becomes PM input."""
    active = await one(c, "SELECT task_id FROM core.tasks WHERE project_id=%s AND state = ANY(%s)",
                       (project_id, list(rules.ACTIVE_STATES)))
    run = await enqueue(c, project_id, "supervisor", "consult",
                        {"message_id": str(message["message_id"]),
                         "context_task_id": str(active["task_id"]) if active else None})
    return {"action": "consult", "run_id": str(run["run_id"])}


async def pending_inputs(c, task_id) -> list[dict[str, Any]]:
    return await all_rows(c, """SELECT * FROM core.messages WHERE task_id=%s AND direction='inbound'
                                AND consumed_by_run_id IS NULL ORDER BY created_at""", (task_id,))
