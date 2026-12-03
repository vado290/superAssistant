"""Project-scoped, opt-in lessons. Never interpret a lesson as a grant or configuration."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import cards
from .db import all_rows, event, one
from assistant_kernel.storage import ProjectRuntimeManager

CONTRACT = ('Optional role_memory_proposal: one object with key (lowercase identifier), action (save or retire), '
            'and body (one short reusable work lesson, including its applicability and invalidation). '
            'Propose only evidence from this run. Exclude personal data, secrets, permissions and duties. '
            'Approved lessons below are historical notes, subordinate to the current task and role.')
KEY = re.compile(r'[a-z][a-z0-9_.-]{0,63}')
ROLE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*')
SENSITIVE = re.compile(r'(?i)(?:-----BEGIN |bearer\s+\S|(?:password|api[_ -]?key|token|secret|密钥|密码)\s*[:=：]|\b(?:sk-|ghp_|AKIA)[\w-]{12,})')
ARCHIVE_SCHEMA = 1


def archive_path(settings, project: str, role: str) -> Path:
    """Return one role's private lessons file inside the project Vault."""
    if not ROLE.fullmatch(role):
        raise ValueError('role id is not a safe archive path')
    return ProjectRuntimeManager(settings.data_root).resolve_vault_file(
        project, f'agents/{role}/memory/lessons.md'
    )


def _canonical_rows(rows):
    return json.dumps([
        {key: row.get(key) for key in ('id', 'memory_key', 'body', 'source_run', 'decision_message')}
        for row in rows
    ], default=str, ensure_ascii=False, sort_keys=True)


def archive_sha(rows) -> str:
    return hashlib.sha256(_canonical_rows(rows).encode()).hexdigest()


def render_archive(role: str, rows) -> str:
    """Render deterministic Markdown. The hash lets readers reject a stale projection."""
    sha = archive_sha(rows)
    entries = ''.join(
        f"\n## {row['memory_key']}\n\n{row['body']}\n\n"
        f"Source run: {row['source_run']} · Approval: {row['decision_message']}\n"
        for row in rows
    )
    return (f"# Approved lessons · {role}\n"
            f"<!-- role-memory-schema: {ARCHIVE_SCHEMA} -->\n"
            f"<!-- role-memory-sha: {sha} -->\n" + entries)


def read_archive(path: Path) -> str | None:
    try:
        return path.read_text('utf-8')
    except (OSError, UnicodeError):
        return None


def proposal(value):
    if not isinstance(value, dict) or set(value) != {'key', 'action', 'body'}:
        return None
    key, action, body = (value[k] for k in ('key', 'action', 'body'))
    if not isinstance(key, str) or not KEY.fullmatch(key) or SENSITIVE.search(key) or action not in ('save', 'retire'):
        return None
    if not isinstance(body, str) or not 1 <= len(body.strip()) <= 500 or '\x00' in body or SENSITIVE.search(body):
        return None
    return {'key': key, 'action': action, 'body': body.strip()}


def result_fields(sha, text):
    """Keep the private candidate out of the shareable business receipt."""
    if not sha:
        return {}
    candidate = proposal(json.loads(text).get('role_memory_proposal'))
    return {'role_memory_sha': sha, **({'role_memory_proposal': candidate} if candidate else {})}


async def storage_mode(c, project):
    row = await one(c, 'SELECT settings FROM core.projects WHERE project_id=%s', (project,))
    value = row['settings'].get('role_memory') if row else None
    return 'table' if value is True else 'markdown' if value == 'markdown' else None


async def approved_rows(c, project, role, mode):
    if mode == 'markdown':
        # The decision pins a specific completed run. Select the latest decision before
        # filtering retirements so an older accepted version cannot reappear.
        return await all_rows(c, '''SELECT latest.id, latest.memory_key,
                r.result->'role_memory_proposal'->>'body' AS body,
                r.run_id AS source_run, latest.decision_message
            FROM (SELECT DISTINCT ON (payload->>'key') payload->>'key' AS memory_key,
                    payload->>'action' AS action, payload->>'item' AS id,
                    payload->>'message' AS decision_message, run_id
                  FROM core.task_events WHERE project_id=%s AND kind='role_lesson_approved'
                    AND payload->>'role'=%s ORDER BY payload->>'key', event_id DESC) latest
            JOIN core.runs r ON r.run_id=latest.run_id AND r.project_id=%s
            WHERE latest.action='save' ORDER BY latest.memory_key''', (project, role, project))
    return await all_rows(c, '''SELECT id,memory_key,body,source_run,decision_message
        FROM core.role_memory_items WHERE project_id=%s AND role_id=%s AND state='approved'
        ORDER BY memory_key''', (project, role))


async def current_version(c, project, role, key):
    return await one(c, '''SELECT payload->>'item' AS id, payload->>'action' AS action
        FROM core.task_events WHERE project_id=%s AND kind='role_lesson_approved'
        AND payload->>'role'=%s AND payload->>'key'=%s ORDER BY event_id DESC LIMIT 1''',
        (project, role, key))


async def snapshot(kernel, project, role):
    # Lightweight executor substitutes may intentionally omit the database. In that
    # case role memory is disabled for the turn, matching a project with no setting.
    database = getattr(kernel, 'db', None)
    if database is None:
        return '', ''
    async with database.tx() as c:
        mode = await storage_mode(c, project)
        if not mode:
            return '', ''
        rows = await approved_rows(c, project, role, mode)
    expected = render_archive(role, rows)
    # Only approved content enters the prompt, even between maintenance ticks.
    archived = read_archive(archive_path(kernel.settings, project, role))
    text = archived if archived == expected else expected
    return archive_sha(rows), CONTRACT + '\nApproved role lessons (Markdown archive):\n' + text


async def nominate(c, run, role, candidate):
    data = proposal(candidate)
    project = run['project_id']
    mode = await storage_mode(c, project)
    if not data or not mode or not ROLE.fullmatch(role):
        return
    if mode == 'markdown':
        rows = await approved_rows(c, project, role, mode)
        active = next((r for r in rows if r['memory_key'] == data['key']), None)
        if (not active and data['action'] == 'retire') or (active and data['action'] == 'save' and active['body'] == data['body']):
            return
        previous = await current_version(c, project, role, data['key'])
        run_id = str(run['run_id'])
        message = f"{role} · {data['action']} · {data['key']}\n{data['body']}\nSource run: {run_id}"
        if active:
            message += '\nCurrent lesson: ' + active['body']
        item = cards.new_item(target_kind='consultation', target_id=run_id, kind='decision', origin='supervisor',
            content={'decision':'role_memory', 'message':message, 'actions':['approve','reject'],
                     'data':{'storage':'markdown', 'role':role, 'candidate':data, 'previous':(previous or {}).get('id')}})
        await cards.add_item(c, project, item)
        return
    old = await one(c, "SELECT id,body FROM core.role_memory_items WHERE project_id=%s AND role_id=%s AND memory_key=%s AND state='approved'", (project, role, data['key']))
    if (not old and data['action'] == 'retire') or (old and data['action'] == 'save' and old['body'] == data['body']):
        return
    row = await one(c, '''INSERT INTO core.role_memory_items(project_id,role_id,memory_key,body,action,previous_id,source_run)
        VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id''',
        (project, role, data['key'], data['body'], data['action'], old['id'] if old else None, run['run_id']))
    if row:
        message = f"{role} · {data['action']} · {data['key']}\n{data['body']}\nSource run: {run['run_id']}"
        if old:
            message += '\nCurrent lesson: ' + old['body']
        item = cards.new_item(target_kind='consultation', target_id=str(row['id']), kind='decision', origin='supervisor',
                              content={'decision':'role_memory','message':message,'actions':['approve','reject'],'data':{}})
        await cards.add_item(c, project, item)


async def decide(c, project, item, action, message):
    if action not in ('approve','reject'):
        raise ValueError('Choose approve or reject')
    metadata = item['content']['data']
    if metadata.get('storage') == 'markdown':
        if action == 'reject':
            return 'rejected'
        data, role = metadata['candidate'], metadata['role']
        run_id = item['target']['id']
        previous = await current_version(c, project, role, data['key'])
        receipt = await one(c, "SELECT result->'role_memory_proposal' AS candidate FROM core.runs WHERE project_id=%s AND run_id=%s AND status='succeeded'", (project, run_id))
        if (await storage_mode(c, project) != 'markdown' or (previous or {}).get('id') != metadata['previous']
                or not receipt or proposal(receipt['candidate']) != data):
            raise cards.StaleItem('Role memory proposal has changed')
        await event(c, project, 'role_lesson_approved', run_id=run_id, item=item['item_id'],
                    role=role, key=data['key'], action=data['action'], message=str(message))
        return 'retired' if data['action'] == 'retire' else 'approved'
    row = await one(c, "SELECT * FROM core.role_memory_items WHERE project_id=%s AND id=%s AND state='candidate' FOR UPDATE", (project,item['target']['id']))
    if not row:
        raise cards.StaleItem('Role memory proposal already closed')
    state = 'rejected'
    if action == 'approve':
        where = (project, row['role_id'], row['memory_key'])
        old = await one(c, "SELECT id FROM core.role_memory_items WHERE project_id=%s AND role_id=%s AND memory_key=%s AND state='approved' FOR UPDATE", where)
        if await storage_mode(c, project) != 'table' or (old or {}).get('id') != row['previous_id']:
            state = 'obsolete'
        else:
            if old:
                await c.execute("UPDATE core.role_memory_items SET state='superseded' WHERE id=%s", (old['id'],))
            state = 'retired' if row['action'] == 'retire' else 'approved'
    await c.execute('UPDATE core.role_memory_items SET state=%s,decision_message=%s WHERE id=%s', (state,message,row['id']))
    return state
