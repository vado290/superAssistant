"""Evidence for independent checks of a design, separate from post-build candidate review.

Machine owns task transitions. Only opt-in, full delivery checks get a version-bound gate.
No new task, thread registration, workspace grants, model authority or schema is required.
"""
from __future__ import annotations

import hashlib
import json
import re
from uuid import UUID

from .db import one, all_rows


def current(task):
    docs = task["documents"]
    return {k: (docs.get(k) or {}).get("sha256") for k in ("task_contract", "solution_design")}


def eligible(task):
    return (task.get("kind") == "delivery" and task.get("stage") == "design"
            and task.get("track") == "full" and task.get("execution_mode") != "operation"
            and all(current(task).values()))


def scoped_return(task, data):
    """Only the just-returned independent record for this registered pair, never a model assertion."""
    if data.get('reason') != 'staff_result' or not eligible(task):
        return None
    check = task['documents'].get('design_check') or {}
    staff = data.get('consulted_role') or {}
    if (staff.get('role_id') == check.get('reviewer') == 'review' and check.get('scope')
            and check.get('independent') is True and check.get('basis') == current(task)
            and check.get('review_run') and staff.get('consultation_run') == check['review_run']):
        return check
    return None


async def routing_context(c, settings, task, check):
    """Read the same scope and originating revision for the prompt and the card decision."""
    reviewer = await one(c, """SELECT r.config_sha256, CASE WHEN NOT b.paused AND b.stage_roles
        AND b.role_delivery AND b.dispatch_mode='team' THEN b.generation END AS generation
        FROM core.pilot_roles r LEFT JOIN core.pilot_threads b USING(project_id)
        WHERE r.project_id=%s AND r.active AND r.role_id='review'""", (task['project_id'],))
    invalid = False
    try:
        grant = scope(settings, task, (reviewer or {}).get('config_sha256'))
    except (ValueError, OSError):
        grant, invalid = None, True
    source = None
    if check:
        source = await one(c, """SELECT r.created_at, CASE WHEN s.input->>'reason' IN ('revise','dependency_update')
                    THEN s.input->>'text' END AS note FROM core.runs r JOIN core.runs s
                ON s.project_id=r.project_id AND s.task_id=r.task_id AND r.input->>'source_run'=s.run_id::text
            WHERE r.project_id=%s AND r.task_id=%s AND r.run_id=%s AND s.run_id=%s
              AND r.run_type='role_turn' AND r.purpose='new_question' AND r.status='succeeded'
              AND s.run_type='supervisor' AND s.purpose='evaluate' AND s.status='succeeded'""",
            (task['project_id'], task['task_id'], check['review_run'], check['source_run']))
    live = bool(source and reviewer and reviewer['config_sha256'] == check['reviewer_config']
                and reviewer['generation'] == check['generation'] and grant == check['scope'])
    return grant, invalid, live, source or {}


def isolated(run):
    data = run.get("input") or {}
    return bool(run.get("task_id") and run["run_type"] == "role_turn"
                and run["purpose"] == "new_question" and data.get("role_id") == "review"
                and data.get("design_check"))


def gates_build(task):
    record = task["documents"].get("design_check")
    if not record:
        return False
    if record.get("scope") and not (
            (record.get('feasibility') or {}).get('verdict') == 'pass'
            and (record.get('design_verdict') or {}).get('verdict') == 'pass'
            and record.get('preflight') and record.get('packet')):
        return True
    return not (record.get("state") == "pass" and record.get("basis") == current(task)
                and record.get("reviewer") == "review" and record.get("review_run")
                and record.get("author_run") and record.get("independent") is True)


async def author(c, task):
    """Only a registered, completed design for this project and this exact revision."""
    return await one(c, """SELECT r.run_id, w.receipt->>'markdown' AS body,
               r.result->'pilot_receipt'->>'native_id' AS session
        FROM core.pilot_role_work w JOIN core.runs r ON r.run_id=w.accepted_run AND r.project_id=w.project_id
        WHERE w.project_id=%s AND w.work_id=%s AND w.role_id='design' AND r.task_id=%s
          AND r.run_type='pm_turn' AND r.status='succeeded'
          AND r.input->'stage_assignment'->>'role_id'='design'
          AND r.result->>'outcome'='completed' AND r.result->'report'->>'sha256'=%s
          AND r.input->'stage_basis'->'documents'->>'task_contract'=%s""",
        (task["project_id"], str(task["task_id"]), task["task_id"],
         current(task)["solution_design"], current(task)["task_contract"]))


def approved_text(excerpts, author_body):
    """Do not let a summary of a different revision stand in for the submitted text."""
    if not isinstance(excerpts, str) or not excerpts.strip() or len(excerpts) > 24000 or not author_body:
        return False
    return all(line.strip() in author_body for line in excerpts.splitlines() if line.strip())


async def session_is_new(c, run, session, shared):
    """Verify physical isolation even if the harness accidentally resumed an earlier turn."""
    if not isinstance(session, str) or not session.strip() or session == shared:
        return False
    previous = await one(c, """SELECT 1 FROM core.runs WHERE project_id=%s AND run_id<>%s
        AND (result->'pilot_receipt'->>'native_id'=%s OR result->>'session_id'=%s) LIMIT 1""",
        (run["project_id"], run["run_id"], session, session))
    return not previous


async def inspect_result(c, task, run, result, *, settings=None):
    """Accept evidence from the actual assigned review worker, never an assertion by the supervisor."""
    inp = run["input"]
    pending = task["documents"].get("design_check") or {}
    basis = current(task)
    author_row = await author(c, task)
    receipt = result.get("pilot_receipt") or {}
    review = (receipt.get("work") or {}).get("design_review")
    record = {**pending, "review_run": str(run["run_id"]), "state": "blocked"}
    if (run.get('error') or {}).get('type') == 'review_preflight':
        return dict(record, reason=run["error"]["reason"], phase="preflight")
    if (not eligible(task) or pending.get("state") != "pending" or pending != inp["design_check"]
            or pending.get("basis") != basis or not author_row or not author_row["session"]
            or str(author_row["run_id"]) != pending.get("author_run")
            or pending.get("source_run") != inp["source_run"]
            or pending.get("generation") != receipt.get("generation")
            or pending.get("reviewer_config") != receipt.get("config_sha256")
            or receipt.get("native_id") == author_row["session"]):
        return dict(record, reason="stale_assignment")
    if (not receipt.get("native_id") or receipt["native_id"] != result.get("session_id")
            or receipt.get("work", {}).get("outcome") != result.get("outcome")):
        return dict(record, reason="missing_session")
    record["independent"] = True
    if result.get("outcome") != "completed" or not isinstance(review, dict):
        return dict(record, reason="incomplete_review")
    if (review.get("requirements_sha") != basis["task_contract"]
            or review.get("design_sha") != basis["solution_design"]
            or review.get("verdict") not in ("pass", "rework", "blocked")
            or not all(isinstance(review.get(k), str) and review[k].strip() for k in ("finding", "evidence"))):
        return dict(record, reason="invalid_review")
    if pending.get("scope"):
        # Compare against the actual current grant and bytes again at acceptance.
        try:
            material = review_material(settings, task, pending)
        except (ValueError, KeyError, OSError, TypeError):
            return dict(record, reason="scope_or_material_changed")
        proof = packet_summary(pending, material)
        preflight = result.get('review_preflight')
        if (not isinstance(preflight, dict) or preflight.get("read_only") is not True
                or not preflight.get('version') or preflight.get("sha256") != proof['body_sha256']
                or result.get("review_packet") != proof):
            return dict(record, reason="preflight_unverified")
        record.update(packet=proof, preflight=preflight,
                      design_verdict={'ref':f"check:{run['run_id']}:design", 'verdict':review['verdict'],
                                      'finding':review['finding'], 'evidence':review['evidence']})
        feasibility = feasibility_receipt(receipt['work'].get("feasibility"),
                                          pending["scope"]["checks"], run["run_id"])
        if not feasibility:
            return dict(record, reason="incomplete_feasibility")
        record["feasibility"] = feasibility
        if feasibility["verdict"] != "pass":
            verdict = 'blocked' if 'blocked' in (feasibility['verdict'],review['verdict']) else 'rework'
            return dict(record, state=verdict, reason="feasibility_not_passed", finding=review['finding'],
                        evidence=review['evidence'])
    return dict(record, state=review["verdict"], finding=review["finding"], evidence=review["evidence"])


async def handoff_index(c, project_id, task_id):
    """Per-version facts from completed runs. pilot_role_work alone only holds the latest receipt."""
    rows = await all_rows(c, """
        WITH history AS (
            SELECT run_id, created_at, started_at, ended_at, status, run_type,
                   count(*) FILTER (WHERE run_type='pm_turn' AND status='succeeded')
                       OVER (ORDER BY created_at,run_id) AS turn,
                   coalesce(input->'stage_assignment'->>'role_id',input->>'role_id') AS actor,
                   input->'stage_basis'->'documents'->>'task_contract' AS contract,
                   input->'stage_basis'->'documents'->>'solution_design' AS design,
                   result->'report'->>'sha256' AS submitted,
                   result->'report'->'ref'->>'revision_id' AS revision,
                   result->'pilot_receipt'->'work'->>'outcome' AS outcome,
                   (result->'pilot_receipt'->>'config_sha256' =
                       coalesce(input->'stage_assignment'->>'config_sha256',input->>'config_sha256'))
                       AS config_match,
                   (result->'pilot_receipt'->'work'->>'markdown' = result->>'markdown') AS body_match
            FROM core.runs WHERE project_id=%s AND task_id=%s AND run_type IN ('pm_turn','role_turn')
        ) SELECT * FROM history WHERE actor IS NOT NULL AND ended_at IS NOT NULL
          ORDER BY created_at DESC,run_id DESC LIMIT 32""", (project_id, task_id))
    # The coordinating PM can use the same registration as Supervisor. Only expose the
    # matching pair and dispositions, never raw review text, approval documents or session IDs.
    if any(row["actor"] == "review" for row in rows):
        task = await one(c, """SELECT documents FROM core.tasks
                            WHERE project_id=%s AND task_id=%s""", (project_id, task_id))
        check = (task["documents"].get("design_check") or {}) if task else {}
        if (check.get("independent") is True and check.get("basis") == current(task)
                and check.get("design_verdict") and check.get("feasibility")):
            for row in rows:
                if (str(row["run_id"]) == check.get("review_run") and row["actor"] == "review"
                        and row["status"] == "succeeded" and row.get("config_match")):
                    row["registered_review"] = {
                        "basis": check["basis"], "state": check["state"], "independent": True,
                        "design_ref": check["design_verdict"]["ref"],
                        "feasibility_ref": check["feasibility"]["ref"],
                        "items": {item["id"]: item["verdict"] for item in check["feasibility"]["items"]}}
    return [{**{key: val for key,val in row.items() if key not in ('turn','run_id','created_at')
               and val is not None}, 'run': str(row['run_id']),
             **({'turn':row['turn']} if row['run_type']=='pm_turn' and row['status']=='succeeded' else {})}
            for row in reversed(rows)]


def handoff_context(entries):
    if not entries:
        return ''
    return ("\nKernel handoff facts (latest 32 finished staffed runs of this task only, UTC). "
            "Start and finish are execution timestamps, not human acknowledgements. A recorded submission "
            "is not approval. Absence here is not proof of absence. Reuse version-matched receipts.\\n"
            + json.dumps(entries, default=str, separators=(',', ':')))


def scope(settings, task, reviewer_config):
    """Control-plane opt-in only. No model-selected file, permission, approver, role or checklist."""
    if settings is None:
        return None
    folder = settings.data_root / 'config' / 'review-scopes'
    if folder.is_symlink():
        raise ValueError('scope folder is not local')
    file = folder / (str(UUID(str(task['task_id']))) + '.json')
    if not file.exists():
        return None
    if file.is_symlink() or file.stat().st_size > 16384:
        raise ValueError('unsafe scope')
    grant = json.loads(file.read_text(encoding='utf-8'))
    if not isinstance(grant, dict) or set(grant) != {
            'approval_ref', 'project_id', 'task_id', 'basis', 'role', 'reviewer_config', 'checks', 'access'}:
        raise ValueError('invalid scope')
    ids = grant.get('checks')
    if (not reviewer_config or grant.get('project_id') != task['project_id']
            or grant.get('task_id') != str(task['task_id'])
            or grant.get('basis') != current(task) or grant.get('reviewer_config') != reviewer_config
            or grant.get('role') != 'review' or grant.get('access') != 'two_revisions_read_only'
            or not isinstance(grant.get('approval_ref'), str)
            or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', grant['approval_ref'])
            or not isinstance(ids, list) or not 1 <= len(ids) <= 128
            or not all(isinstance(i, str) and re.fullmatch(r'[\w.-]{1,48}', i) for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('scope missing or mismatched')
    return {'approval_ref': grant['approval_ref'], 'checks': ids,
            'sha256': hashlib.sha256(json.dumps(grant, sort_keys=True).encode()).hexdigest()}


def review_material(settings, task, pending):
    """Only immutable, approved document bodies, never an author's directory or a raw envelope."""
    from assistant_kernel.services.document_runtime import TaskDocumentService
    from .rules import approval_valid
    if (not eligible(task) or not approval_valid(task,'requirements') or current(task) != pending["basis"]
            or task['documents'].get('design_check') != pending
            or scope(settings,task,pending['reviewer_config']) != pending['scope']):
        raise ValueError('authorization changed')
    material = {}
    for kind, digest in pending['basis'].items():
        ref = task['documents'][kind]['ref']
        record = TaskDocumentService(settings).read(task['project_id'], ref)
        role = 'requirements' if kind == 'task_contract' else 'design'
        if (ref['sha256'] != digest or record['task_id'] != str(task['task_id'])
                or record['payload'].get('author_role') != role
                or str(record['run_id']) != pending['authors'][role]):
            raise ValueError('revision not bound to the assigned task and author')
        body = record['payload']['markdown']
        if not isinstance(body,str) or not body.strip():
            raise ValueError('missing body')
        material[kind+'.md'] = body.encode('utf-8')
    return material


def packet_summary(pending, material):
    return {'revisions': pending['basis'], 'approved_by_ref':pending['scope']['approval_ref'],
            'role':'review', 'config_sha256':pending['reviewer_config'], 'author_runs':pending['authors'],
            'generation':pending['generation'], 'assignment':pending['source_run'],
            'author_roles_distinct':True, 'fresh_session_required':True,
            'body_sha256':{name:hashlib.sha256(data).hexdigest() for name,data in material.items()}}


def feasibility_receipt(payload, expected, run_id):
    """Validate the checklist as a set. No overall pass can fill in a missing or failed item."""
    if not isinstance(payload, dict) or not isinstance(payload.get('items'), list):
        return None
    rows = payload['items']
    if len(rows) != len(expected):
        return None
    by_id = {}
    for entry in rows:
        if not isinstance(entry,dict) or entry.get('id') not in expected:
            return None
        if entry.get('verdict') not in ('pass','blocked','rework'):
            return None
        fields = ('environment','evidence','counterexample','pass_if','fail_if','action')
        if not all(isinstance(entry.get(f), str) and 0 < len(entry[f].strip()) <= 1500 for f in fields):
            return None
        by_id[entry['id']] = {f:entry[f] for f in ('id','verdict',*fields)}
    if set(by_id) != set(expected):
        return None
    statuses = {row['verdict'] for row in rows}
    verdict = 'blocked' if 'blocked' in statuses else 'rework' if 'rework' in statuses else 'pass'
    if payload.get('verdict') != verdict:
        return None
    return {'ref':f'check:{run_id}:feasibility','verdict':verdict,'items':[by_id[x] for x in expected]}


async def build_blocked(c, settings, task):
    """Enforce explicit scope even before the first review and on stale build cards."""
    if gates_build(task):
        return True
    if not eligible(task) or not settings:
        return False
    record = task['documents'].get('design_check') or {}
    try:
        required = scope(settings, task, record.get('reviewer_config'))
        if not required and not record.get('scope'):
            return False
        if not required or required != record.get('scope'):
            return True
        row = await one(c, """SELECT r.config_sha256, b.generation FROM core.pilot_roles r
           JOIN core.pilot_threads b USING(project_id)
           WHERE r.project_id=%s AND r.role_id='review' AND r.active AND NOT b.paused
           AND b.stage_roles AND b.role_delivery AND b.dispatch_mode='team'""", (task['project_id'],))
        if not row or row['config_sha256'] != record['reviewer_config'] or row['generation'] != record['generation']:
            return True
        # Re-read both registered files to catch replacement after receipt but before approval.
        return packet_summary(record, review_material(settings,task,record)) != record['packet']
    except (ValueError, OSError, TypeError, KeyError):
        return True
