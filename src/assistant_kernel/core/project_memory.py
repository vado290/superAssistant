"""Project-local conversation notes. The event ledger owns revisions, never a model session."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re

from assistant_kernel.core.db import all_rows, event, lock_project, one
from assistant_kernel.core import i18n, iterlog

ENTRY = 'memory_entry'
PREFIX = 'followup:'
KEY = re.compile(r'[\w.-]{1,80}')
LANE = {'preference': 'rule', 'correction': 'rule', 'idea': 'idea', 'exception': 'exception',
        'followup': 'followup', 'cancel': 'followup'}


async def policy(c, pid):
    row = await one(c, """SELECT settings->'project_memory' AS config FROM core.projects
        WHERE project_id=%s AND status='active'""", (pid,))
    cfg = row and row['config']
    return cfg if isinstance(cfg, dict) and isinstance(cfg.get('owner_id'), str) and cfg['owner_id'] else {}


def owner_text(msg, owner):
    if (not owner or not msg or msg.get('user_id') != owner or msg.get('direction') != 'inbound'
            or msg['channel'] not in ('discord', 'card') or msg['body'].get('handoff_from')):
        return ''
    b = msg['body']
    card = b.get('card_action')
    if not card:
        return b.get('text') or ''
    if card['action'] == 'answer_page':
        return ''
    v = card['values']
    return ' '.join(str(t) for t in [v.get('text'), *(v.get('answers') or {}).values()]
                    if t and not str(t).startswith(('(saved as project credential ', '(model setup: ')))


async def entries(c, pid, owner):
    # Arrival time on the server, never the order in which the model finished.
    rows = await all_rows(c, """SELECT DISTINCT ON (payload->>'lane',payload->>'key')
        event_id,task_id,payload FROM core.task_events WHERE project_id=%s AND kind='memory_entry'
        AND payload->>'owner'=%s ORDER BY payload->>'lane',payload->>'key',event_id DESC""", (pid, owner))
    return {(r['payload']['lane'], r['payload']['key']): dict(r['payload'], revision=r['event_id'],
            task_id=r['task_id']) for r in rows}


def normalize(raw):
    if not isinstance(raw, dict):
        raise ValueError('object')
    k, kind = raw.get('key'), raw.get('kind')
    if not isinstance(k, str) or not KEY.fullmatch(k) or not isinstance(kind, str) or kind not in LANE:
        raise ValueError('kind/key')
    value = raw.get('text')
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 800 or '\x00' in value:
        raise ValueError('text')
    row = dict(kind=kind, lane=LANE[kind], key=k, text=' '.join(value.split()),
               strategy=kind=='correction' and raw.get('strategy') is True)
    if kind in ('exception','followup'):
        # Require an explicit civil zone and a matching offset (including DST).
        when = datetime.fromisoformat(str(raw.get('at','')).replace('Z','+00:00'))
        zone = ZoneInfo(str(raw.get('zone','')))
        if when.tzinfo is None or when.astimezone(zone).utcoffset() != when.utcoffset():
            raise ValueError('date')
        row.update(at=when.astimezone(timezone.utc).isoformat(), zone=zone.key)
    if kind == 'followup':
        for name in ('evidence','next'):
            x = raw.get(name)
            if not isinstance(x,str) or not 0 < len(x.strip()) <= 400:
                raise ValueError(name)
            row[name] = ' '.join(x.split())
        row.update(responsible='pm', report=raw.get('report') is True)
    return row


async def sources(c, run, task, owner):
    inp = run['input']
    ids = [inp.get('message_id'), inp.get('source_message_id')]
    if task and not any(ids) and not inp.get('consulted_role') and task.get('kind')!='evolution':
        ids.append(task.get('source_message_id'))
    rows = await all_rows(c, """SELECT * FROM core.messages WHERE project_id=%s AND user_id=%s
        AND (message_id=ANY(%s::uuid[]) OR consumed_by_run_id=%s) ORDER BY created_at,message_id""",
        (run['project_id'], owner, [str(v) for v in ids if v], run['run_id']))
    return [r for r in rows if owner_text(r,owner)]


async def record(c, run, result, task=None):
    """Bound to the original inbound rows. Skip malformed optional output, never the main contract."""
    if (run['input'].get('consulted_role') or 'memory' not in result or result.get('invalid_output')
            or result.get('outcome')=='invalid_output' or result.get('decision')=='invalid_output'):
        return
    pid = run['project_id']
    owner = (await policy(c,pid)).get('owner_id')
    if not owner or run['input'].get('stage_assignment') or run['input'].get('role_assignment') or run.get('pilot_binding'):
        return
    messages = await sources(c, run, task, owner)
    if not messages:
        return
    current = await entries(c,pid,owner)
    notes = []
    data = result['memory']
    for raw in data if isinstance(data,list) else [None]:
        try:
            row = normalize(raw)
            msg = next((m for m in messages if str(m['message_id']) == raw.get('source')),
                       messages[0] if len(messages)==1 and not raw.get('source') else None)
            if not msg:
                raise ValueError('source')
            # Do not allow a model to smuggle a different principal or an approval into the record.
            if any(not ch.isprintable() for ch in row['text']) or any(
                    isinstance(v,str) and '\x00' in v for v in row.values()):
                raise ValueError('text')
        except (ValueError, TypeError, OverflowError, OSError, ZoneInfoNotFoundError, UnicodeError):
            await event(c,pid,'memory_skipped',run_id=run['run_id'],task_id=run.get('task_id'),
                        sources=[str(m['message_id']) for m in messages],owner=owner)
            continue
        key = row['lane'],row['key']
        old = current.get(key)
        row.update(owner=owner, source=str(msg['message_id']), said_at=msg['created_at'].isoformat())
        if old and (old['said_at'],old['source']) >= (row['said_at'],row['source']):
            continue
        if old:
            row['replaces'] = old.get('revision')
        await event(c,pid,ENTRY,task_id=run.get('task_id') or run['input'].get('context_task_id'),
                    run_id=run['run_id'],**row)
        current[key] = row
        if row['lane']=='rule':
            notes.append(f"memory.{row['key']} · {row['text']}")
    if notes:
        await event(c,pid,'profile_observed',task_id=run.get('task_id'),run_id=run['run_id'],
                    source_run=str(run['run_id']),user_id=owner,items=notes,project_memory=True)


async def open_reviews(c, pid, rows):
    items = [r for (lane,_),r in rows.items() if lane=='followup' and r['kind']=='followup']
    if not items:
        return []
    tasks = await all_rows(c, """SELECT source_ref,state,task_id,documents->'review_result' AS result,
        EXISTS (SELECT 1 FROM core.runs r WHERE r.task_id=t.task_id AND r.run_type='pm_turn'
                AND r.started_at IS NOT NULL) AS accepted FROM core.tasks t
        WHERE project_id=%s AND source_ref=ANY(%s) AND kind='evolution'""",
        (pid,[PREFIX+str(r['revision']) for r in items]))
    by_ref = {t['source_ref']:t for t in tasks}
    return [(r,by_ref.get(PREFIX+str(r['revision']))) for r in items]


def approved(row,cfg):
    grants=cfg.get('approved_reviews')
    return (isinstance(grants,dict) and grants.get(row['key'])==row['source']
            and cfg.get('paused') is not True)


async def view(c,pid,owner,profile='',*,now=None,overview=False,task_id=None,topic=''):
    cfg = await policy(c,pid)
    if not owner or owner!=cfg.get('owner_id'):
        return profile
    now = now or datetime.now(timezone.utc)
    rows = await entries(c,pid,owner)
    rules, ideas, work, changes = [],[],[],[]
    known = {'memory.'+r['key'] for r in rows.values() if r['lane']=='rule'}
    # The user profile is an asynchronous mirror. Never show both the mirrored and pending value.
    rules += [s for s in profile.splitlines() if s.removeprefix('- ').split('@')[0] not in known]
    def relevant(r):
        return overview or (task_id and str(r['task_id'])==str(task_id)) or r['key'].casefold() in topic.casefold()
    for (lane,key),r in rows.items():
        if lane == 'exception' or lane=='followup':
            continue
        line=f"{key} · {r['text']}"
        if lane=='idea' and not relevant(r):
            continue
        if lane=='idea':
            ideas.append(line)
        else:
            rules.append(line)
            if r['kind']=='correction' and (overview or r['strategy']):
                changes.append(f"{key} · {r['said_at'][:10]}" + (' · pending formal revision' if r['strategy'] else ''))
    for (lane,key),r in rows.items():
        if lane=='exception' and datetime.fromisoformat(r['at'])>now:
            rules.append(f"{key} (temporary until {r['at']}, overrides standing rule) · {r['text']}")
    for r,t in await open_reviews(c,pid,rows):
        if not relevant(r):
            continue
        if t and t['state']=='completed' and t['result']:
            ideas.append(f"{r['key']} · {t['result']['conclusion']} · {t['result']['evidence']}")
            continue
        state = ('needs verification' if t and (t['state']=='cancelled' or not approved(r,cfg)) else
                 'accepted' if t and t['accepted'] else 'queued' if t else
                 'registered' if approved(r,cfg) else 'registered, authorization pending')
        work.append(f"PM · {state} · {r['key']} · {r['at']} ({r['zone']}) · {r['text']} · {r['next']}")
    pending = await all_rows(c, """SELECT DISTINCT m.message_id FROM core.messages m
        JOIN core.task_events e ON e.project_id=m.project_id AND e.kind IN ('memory_skipped','memory_pending')
        AND (e.payload->'sources') ? m.message_id::text WHERE m.project_id=%s AND m.user_id=%s
        AND NOT EXISTS (SELECT 1 FROM core.task_events a WHERE a.project_id=m.project_id
            AND a.kind='memory_entry' AND a.payload->>'source'=m.message_id::text)""", (pid,owner))
    if pending and overview:
        work.append(i18n.t('memory.unchecked',count=len(pending)))
    sections = [('rules',rules),('ideas',ideas),('work',work),('changes',changes)]
    return '\n'.join((i18n.t('memory.'+name)+'\n' if overview else '')+
                     '\n'.join(v if v.startswith('- ') else '- '+v for v in values)
                     for name,values in sections if values or overview)


async def context(kernel,run,message,profile,task=None):
    if not message or run.get('pilot_binding') or run['input'].get('stage_assignment') or run['input'].get('role_assignment'):
        return profile
    async with kernel.db.tx() as c:
        pid=run['project_id']
        owner=(await policy(c,pid)).get('owner_id')
        if not owner or not message or message.get('user_id')!=owner or message.get('project_id')!=pid:
            return profile
        result=await view(c,pid,owner,profile,task_id=run.get('task_id') or run['input'].get('context_task_id'),
                          topic=owner_text(message,owner))
        eligible=await sources(c,run,task,owner)
        if eligible:
            from assistant_kernel.core.executors.common import prompt_text
            result+='\n'+prompt_text('project-memory')
            result+='\nOwner message references (in chronological order): '+', '.join(str(m['message_id']) for m in eligible)
        return result


async def pending_strategy(kernel,pid,run):
    if not run or run.get('pilot_binding') or run.get('run_type')!='pm_turn' or run['input'].get('stage_assignment') or run['input'].get('role_assignment'):
        return ''
    async with kernel.db.tx() as c:
        cfg=await policy(c,pid)
        if not cfg:
            return ''
        rows=await entries(c,pid,cfg['owner_id'])
        return '\n'.join(f"- {r['key']} · revision {r['revision']} · {r['source']} · {r['text']}"
                         for r in rows.values() if r['strategy'])


def due_task(task):
    return bool(task and task['kind']=='evolution' and task.get('origin')=='schedule'
                and str(task.get('source_ref') or '').startswith(PREFIX))


async def live(c, task):
    pid=task['project_id']
    cfg=await policy(c,pid)
    if not cfg or cfg.get('paused'):
        return False
    if not due_task(task):
        r=await one(c,"SELECT settings->'weekly_evolution' AS enabled FROM core.projects WHERE project_id=%s",(pid,))
        return task['origin']=='schedule' and task['kind']=='evolution' and r['enabled'] is True
    current=await entries(c,pid,cfg['owner_id'])
    return any(r['kind']=='followup' and PREFIX+str(r['revision'])==task['source_ref']
               and approved(r,cfg) and str(task['source_message_id'])==r['source'] for r in current.values())


async def schedule(kernel, now=None):
    """One read-only review per explicitly authorized revision, independent of weekly scheduling."""
    from assistant_kernel.core import machine, operations
    now=now or datetime.now(timezone.utc)
    async with kernel.db.tx() as c:
        projects=await all_rows(c,"""SELECT project_id FROM core.projects JOIN core.project_lifecycle USING(project_id)
             WHERE status='active' AND lifecycle_state='ready' AND settings ? 'project_memory' AND kind<>'chief_of_staff'""")
    for project in projects:
        pid=project['project_id']
        async with kernel.db.tx() as c:
            await lock_project(c,pid)
            cfg=await policy(c,pid)
            if not cfg or cfg.get('paused') or operations.MAX_TURNS < 1:
                continue
            rows=await entries(c,pid,cfg['owner_id'])
            for r,t in await open_reviews(c,pid,rows):
                if t or not approved(r,cfg) or datetime.fromisoformat(r['at'])>now:
                    continue
                ref=PREFIX+str(r['revision'])
                await machine.create_task(c,pid,goal=i18n.t('memory.review_goal'),kind='evolution',
                    origin='schedule',source_message_id=r['source'],source_ref=ref,idempotency_key=pid+':'+ref)
                break


async def review_material(kernel,task):
    async with kernel.db.tx() as c:
        if not await live(c,task):
            return ''
        cfg=await policy(c,task['project_id'])
        rows=await entries(c,task['project_id'],cfg['owner_id'])
        r=next(r for r in rows.values() if PREFIX+str(r['revision'])==task['source_ref'])
        return f"Authorized read-only check: {r['text']}\nEvidence: {r['evidence']}\nNext: {r['next']}\nReport required: {r['report']}"


async def quiet_review(c,task,run,result):
    if (task['kind']!='evolution' or task['origin']!='schedule' or run['input'].get('reason')!='pm_completed'
            or result.get('decision')!='propose_complete' or result.get('review_verified') is not True
            or result.get('tasks') or result.get('propose_personnel') or result.get('questions')
            or not await live(c,task)):
        return False
    report=task['documents'].get('improvement_proposal') or {}
    outcome=task['documents'].get('review_result') or {}
    if (not report.get('sha256') or report.get('effect_review_error') or outcome.get('decision') is not False
            or not all(isinstance(outcome.get(k),str) and outcome[k].strip()
                       for k in ('evidence','conclusion','counterexample','next'))):
        return False
    _,problems=await iterlog.resolve_effect_reviews(c,task['project_id'],report.get('effect_reviews'))
    if problems:
        return False
    if await one(c,"""SELECT 1 FROM core.messages WHERE task_id=%s AND direction='inbound'
                       AND consumed_by_run_id IS NULL AND message_id IS DISTINCT FROM %s""",
                 (task['task_id'],task['source_message_id'])):
        return False
    if due_task(task):
        cfg=await policy(c,task['project_id'])
        rows=await entries(c,task['project_id'],cfg['owner_id'])
        return next(r for r in rows.values() if PREFIX+str(r['revision'])==task['source_ref'])
    return True


async def pending(c,task,source):
    """Keep a late free-text input visible without pretending it was a commitment."""
    pid=task['project_id']
    cfg=await policy(c,pid)
    if not cfg or not source:
        return
    msg=await one(c,"SELECT * FROM core.messages WHERE project_id=%s AND message_id=%s",(pid,source))
    if not owner_text(msg,cfg['owner_id']):
        return
    if await one(c,"""SELECT 1 FROM core.task_events WHERE project_id=%s AND
          ((kind='memory_entry' AND payload->>'source'=%s) OR
           (kind IN ('memory_pending','memory_skipped') AND (payload->'sources') ? %s))""",
          (pid,str(source),str(source))):
        return
    await event(c,pid,'memory_pending',task_id=task['task_id'],sources=[str(source)],owner=cfg['owner_id'])
    if cfg.get('check_last_input') is True and not cfg.get('paused'):
        from assistant_kernel.core import machine, operations
        if task['turn_count'] < operations.MAX_TURNS:
            await machine.enqueue(c,pid,'supervisor','consult',
                {'message_id':str(source),'context_task_id':str(task['task_id']),'memory_only':True})
