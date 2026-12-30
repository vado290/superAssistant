"""Version-bound staffing decisions. Call under the Kernel's project lock."""
import asyncio
import re
from hashlib import sha256
import json

from psycopg.types.json import Jsonb
from assistant_kernel.core import cards, stage_roles
from assistant_kernel.core.db import one, all_rows

FIXED = ('pm', *stage_roles.ROLES)
ID = re.compile(r'[a-z][a-z0-9_-]{0,63}\Z')


def load_candidate(settings, project, role, *, withheld=()):
    from assistant_kernel.core.executors.common import load_agent
    from assistant_kernel.core.executors.job import load_product_agent
    config = (load_agent(settings, project, 'pm', native=False) if role == 'pm'
              else load_product_agent(settings, project, role, withheld=withheld))
    if config.agent_id != role:
        raise ValueError('Role configuration identity mismatch')
    return config


def profile(settings, project, role, *, withheld=()):
    config = load_candidate(settings, project, role, withheld=withheld)
    return dict(config_sha256=config.config_sha256, duties=config.role_text,
                skills=list(config.skill_labels), configured_tools=list(config.allowed_tools))


def approved_snapshot(settings, project, role, expected):
    from assistant_kernel.core import role_versions
    withheld = expected.get('pending_skills', ())
    config = load_candidate(settings, project, role, withheld=withheld)
    if config.config_sha256 != expected['config_sha256']:
        raise cards.StaleItem('Role files changed before activation')
    value = role_versions.capture(settings, project, config)
    if load_candidate(settings, project, role, withheld=withheld) != config:
        raise cards.StaleItem('Role files changed while preparing the approved version')
    return Jsonb(value)


def _text(data, key, maximum=1200):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError('Missing or oversized personnel field: ' + key)
    return value.strip()


def draft_material(settings, project, role, duties):
    """Compute exactly the digest consumed by the ordinary product loader, without publishing files."""
    from pathlib import Path
    import yaml
    folder = settings.data_root / 'vaults' / project / 'agents' / role
    if folder.parent.resolve() != folder.parent.absolute() or folder.is_symlink():
        raise ValueError('Role directory must be inside the project')
    files = {'config.yaml': yaml.safe_dump({'schema_version':'agent-config.v2', 'agent_id':role,
        'agent_key':f'project:{project}:{role}', 'kind':'worker', 'status':'active', 'role':'role.md',
        'tools':[], 'strict_job_tools':True}), 'role.md': duties + '\n'}
    if folder.exists():
        raise ValueError('A candidate role directory already exists; inspect the published candidate instead')
    h = sha256(b'core-skills.v2\0')
    from assistant_kernel.core import skills
    vault = folder.parent.parent
    selection = skills.select(vault, settings.data_root, role=role, stage=None, purpose='job',
                              capabilities=skills.project_config(vault)['capabilities'], project_kind='business')
    material = {folder/name: body.encode() for name, body in files.items()}
    material.update({path: path.read_bytes() for path in selection.files})
    for path, body in sorted(material.items()):
        h.update(path.as_posix().encode() + b'\0' + body + b'\0')
    return folder, files, dict(config_sha256=h.hexdigest(), duties=duties+'\n', skills=selection.labels, configured_tools=[])


def publish_draft(settings, project, role, duties):
    from tempfile import TemporaryDirectory
    folder, files, _ = draft_material(settings, project, role, duties)
    with TemporaryDirectory(dir=folder.parent) as temp:
        from pathlib import Path
        staged = Path(temp)/'role'
        staged.mkdir()
        for name, body in files.items():
            (staged/name).write_bytes(body.encode('utf-8'))
        staged.rename(folder)


async def preview(c, settings, project, proposal):
    operation = _text(proposal, 'operation', 16)
    change = {'operation': operation, 'reason': _text(proposal, 'reason'),
              'shared_scope': _text(proposal, 'shared_scope', 200)}
    thread = await one(c, 'SELECT * FROM core.pilot_threads WHERE project_id=%s', (project,))
    if operation == 'enroll':
        from assistant_kernel.core import gitdelivery
        kind = await one(c, 'SELECT kind,status FROM core.projects WHERE project_id=%s', (project,))
        if thread or kind != {'kind': 'business', 'status': 'active'} or gitdelivery.config(settings, project):
            raise ValueError('Enrollment requires an active file-delivery business project outside the pilot')
        busy = await one(c, '''SELECT 1 FROM core.tasks WHERE project_id=%s AND state NOT IN ('completed','cancelled','failed')
            UNION ALL SELECT 1 FROM core.runs WHERE project_id=%s AND run_type IN ('job','role_turn','pm_turn')
            AND status IN ('queued','running','reconciling') LIMIT 1''', (project,project))
        if busy:
            raise ValueError('Finish pending work before enrollment')
        change['public_background'] = _text(proposal, 'public_background')
        lifecycle = await one(c,'SELECT lifecycle_state FROM core.project_lifecycle WHERE project_id=%s',(project,))
        if not lifecycle or lifecycle['lifecycle_state'] != 'ready':
            raise ValueError('Project bootstrap is incomplete')
        # Explicitly enumerate all existing staff. Only verified configurations can enter a shared thread.
        extras = proposal.get('business_roles', [])
        if not isinstance(extras, list) or any(not isinstance(x,str) or not ID.fullmatch(x) or x in (*FIXED,'supervisor') for x in extras):
            raise ValueError('Invalid additional business roles')
        jobs = await all_rows(c,"SELECT spec->>'entry' AS entry FROM core.jobs WHERE project_id=%s AND status <> 'retired' AND spec->>'type'='agent'",(project,))
        if any(j['entry'].removeprefix('agents/') not in (*FIXED,*extras) for j in jobs):
            raise ValueError('Include every scheduled employee in the enrollment preview')
        change['business_roles'] = sorted(set(extras))
        change['profiles'] = {r: await asyncio.to_thread(profile,settings,project,r) for r in (*FIXED,*change['business_roles'])}
        from assistant_kernel.core import skills
        record = skills.offered(settings.data_root / 'vaults' / project) or {}
        if 'offered_roles' in record:
            for role in stage_roles.ROLES:
                expected = f'stage-{role}-method@'
                if not any(label.startswith(expected) for label in change['profiles'][role]['skills']):
                    raise ValueError(f'{role}: required method is missing or disabled; review adoption before enrollment')
        return change
    if operation not in ('hire','revise','merge','retire','verify_skills') or not thread or thread['dispatch_mode'] != 'team' or not thread['role_delivery']:
        raise ValueError('Unknown personnel operation or project has not enrolled')
    narrow = thread['shared_scope'] != change['shared_scope']
    if thread['paused'] or thread['holder'] or (narrow and operation != 'merge'):
        raise ValueError('Thread occupied, paused or incompatible with the requested visibility scope')
    role = _text(proposal, 'role_id', 64)
    if not ID.fullmatch(role) or role == 'supervisor' or role in FIXED and operation != 'revise':
        raise ValueError('Choose a project business role')
    current = await one(c,'SELECT active,revision,config_sha256 FROM core.pilot_roles WHERE project_id=%s AND role_id=%s',(project,role))
    if (operation == 'hire' and current) or (operation != 'hire' and not (current or {}).get('active')):
        raise ValueError('Role lifecycle changed')
    change.update(role_id=role, previous=current, generation=thread['generation'])
    if operation == 'verify_skills':
        from uuid import UUID
        appointment = str(UUID(_text(proposal, 'appointment_id', 36)))
        pending = await one(c, '''SELECT d.proposal FROM core.personnel_decisions d JOIN core.runs r
            ON r.project_id=d.project_id AND r.input->>'decision_id'=d.item_id::text
            WHERE d.project_id=%s AND d.item_id=%s AND d.approved AND d.proposal->>'role_id'=%s
            AND d.proposal->>'operation'='hire' AND r.purpose='first_assignment' AND r.status='queued' ''',
            (project,appointment,role))
        if not pending or not pending['proposal'].get('required_skills'):
            raise ValueError('No waiting skill-dependent appointment')
        required = pending['proposal']['required_skills']
        active = await asyncio.to_thread(profile, settings, project, role, withheld=required)
        candidate = await asyncio.to_thread(profile, settings, project, role)
        if active['config_sha256'] != current['config_sha256'] or not set(required) <= set(candidate['skills']):
            raise ValueError('Install the exact required skills and preserve the approved baseline')
        if await one(c, "SELECT 1 FROM core.runs WHERE project_id=%s AND purpose='skill_trial' AND input->>'appointment_id'=%s AND status IN ('queued','running','reconciling')", (project,appointment)):
            raise ValueError('Skill trial already pending')
        return dict(change, appointment_id=appointment, required_skills=required, profile=candidate,
                    exercise=_text(proposal,'exercise'), expected_summary=_text(proposal,'expected_summary'))
    if operation in ('hire','revise'):
        change.update(first_task=_text(proposal,'first_task'), acceptance=_text(proposal,'acceptance'))
        if operation == 'hire' and proposal.get('duties'):
            change['duties'] = _text(proposal,'duties')
            _, _, change['profile'] = draft_material(settings,project,role,change['duties'])
        else:
            change['profile'] = await asyncio.to_thread(profile,settings,project,role)
    if operation == 'hire' and 'required_skills' in proposal:
        required = proposal['required_skills']
        if (not isinstance(required,list) or len(required)>32 or any(not isinstance(s,str) or not
                re.fullmatch(r'[A-Za-z0-9_.-]{1,100}@[A-Za-z0-9_.-]{1,64}',s) for s in required)
                or len(set(s.split('@')[0] for s in required)) != len(required)):
            raise ValueError('Specify distinct skill names with exact versions')
        change['required_skills'] = sorted(required)
        if required:
            if 'duties' not in change:
                change['profile'] = await asyncio.to_thread(profile, settings, project, role, withheld=required)
            change['profile']['pending_skills'] = sorted(required)
    successor = proposal.get('successor')
    if operation == 'merge' and not successor:
        raise ValueError('Merge requires a successor')
    if successor:
        if operation not in ('merge','retire') or not isinstance(successor,str) or not ID.fullmatch(successor) or successor==role:
            raise ValueError('Invalid successor')
        row = await one(c,'SELECT revision,config_sha256 FROM core.pilot_roles WHERE project_id=%s AND role_id=%s AND active',(project,successor))
        if not row or (await asyncio.to_thread(profile,settings,project,successor))['config_sha256'] != row['config_sha256']:
            raise ValueError('Successor is unavailable or changed')
        change.update(successor=successor, successor_version=row)
    jobs = await all_rows(c,"SELECT job_id,spec FROM core.jobs WHERE project_id=%s AND status <> 'retired' AND spec->>'entry'=%s ORDER BY job_id",(project,'agents/'+role))
    change['jobs'] = {j['job_id']: sha256(json.dumps(j['spec'],sort_keys=True).encode()).hexdigest() for j in jobs}
    if operation != 'hire':
        queued = await one(c, """SELECT 1 FROM core.runs WHERE project_id=%s AND status IN ('queued','running','reconciling') AND
            (input->>'role_id'=%s OR input->'role_assignment'->>'role_id'=%s OR input->'spec'->>'entry'=%s OR input->>'staffed_role'=%s
             OR input->'stage_assignment'->>'role_id'=%s) LIMIT 1""",(project,role,role,'agents/'+role,role,role))
        if queued:
            raise ValueError('Drain queued or running assignments before changing this role')
        incoming = await one(c,'SELECT 1 FROM core.role_job_transfers WHERE project_id=%s AND successor=%s UNION ALL SELECT 1 FROM core.role_transfers WHERE project_id=%s AND successor=%s LIMIT 1',(project,role,project,role))
        if incoming and operation in ('merge','retire'):
            raise ValueError('Resolve previous handovers before retiring this successor')
    work = await all_rows(c,'SELECT work_id,accepted_run::text AS accepted_run FROM core.pilot_role_work WHERE project_id=%s AND role_id=%s ORDER BY work_id',(project,role))
    change['work'] = work
    if narrow:
        # The scope label is descriptive. Authority comes from the exact material on the card.
        pending = await one(c, """SELECT 1 FROM core.runs WHERE project_id=%s
            AND run_type IN ('job','role_turn','pm_turn') AND status IN ('queued','running','reconciling')
            UNION ALL SELECT 1 FROM core.pilot_writers WHERE project_id=%s AND revoked AND released_at IS NULL
            UNION ALL SELECT 1 FROM core.tasks WHERE project_id=%s AND state NOT IN ('completed','cancelled','failed') LIMIT 1""", (project,project,project))
        if pending:
            raise ValueError('Finish or reconcile old work before rotating the shared thread')
        selected = proposal.get('summary_work_ids')
        if (not isinstance(selected, list) or not selected or not all(isinstance(x,str) for x in selected)
                or len(set(selected)) != len(selected)):
            raise ValueError('Select the work IDs whose summary may be handed over')
        records = await all_rows(c, """SELECT w.work_id,w.accepted_run::text AS source_run,w.receipt->'summary' AS summary
            FROM core.pilot_role_work w JOIN core.runs r ON r.run_id=w.accepted_run
            WHERE w.project_id=%s AND w.role_id=%s AND w.work_id=ANY(%s)
            AND r.result->'pilot_receipt'->>'generation'=%s ORDER BY w.work_id""",
            (project,role,selected,str(thread['generation'])))
        if len(records) != len(selected) or any(not isinstance(r['summary'],str) or not r['summary'].strip() for r in records):
            raise ValueError('Each selected summary must have an accepted version in the current generation')
        if any('job:'+job not in selected for job in change['jobs']):
            raise ValueError('Approve a summary for each continuing job before transferring it')
        change.update(summary_work_ids=sorted(selected), materials=records,
                      public_background=_text(proposal,'public_background'), old_native_id=thread['native_id'],
                      next_generation=thread['generation']+1)
    if operation == 'retire' and (jobs or work) and not successor:
        raise ValueError('Assign a successor before retiring a role with jobs or work')
    return change


async def item(c, settings, project, proposal, kind, target):
    import json
    data = await preview(c, settings, project, proposal)
    message = '项目岗位变更，请核对职责、首项工作、岗位版本及可见资料范围。批准即允许所列岗位读取该范围的共享历史。\n' + json.dumps(data,ensure_ascii=False,indent=2)
    if 'next_generation' in data:
        message = '批准后项目将启用新一代共享线程。可移交的旧材料仅限以下列出的摘要，公共背景也按本卡重新设定。\n' + json.dumps(data,ensure_ascii=False,indent=2)
    return cards.new_item(target_kind=kind,target_id=str(target),kind='decision',origin='supervisor',
                          content={'decision':'personnel','message':message,'actions':['approve','reject'],'data':data})


async def decide(c, settings, project, item, action, message):
    if action not in ('approve','reject'):
        raise ValueError('Personnel decisions accept approve or reject')
    data = item['content']['data']
    approved = action == 'approve'
    if approved and await preview(c,settings,project,data) != data:
        raise cards.StaleItem('Personnel materials changed; issue a new preview')
    await c.execute('INSERT INTO core.personnel_decisions(item_id,project_id,approval_message,approved,proposal) VALUES (%s,%s,%s,%s,%s)',
                    (item['item_id'],project,message,approved,Jsonb(data)))
    if not approved:
        return
    op = data['operation']
    if op == 'enroll':
        await c.execute('INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,stage_roles) VALUES (%s,%s,%s,true,true)',(project,data['shared_scope'],data['public_background']))
        for role,p in data['profiles'].items():
            runtime = await asyncio.to_thread(approved_snapshot, settings, project, role, p)
            await c.execute('INSERT INTO core.pilot_roles(project_id,role_id,config_sha256,appointment,approved_runtime) VALUES (%s,%s,%s,%s,%s)',(project,role,p['config_sha256'],Jsonb(p),runtime))
        return
    role = data['role_id']
    if op == 'verify_skills':
        from assistant_kernel.core.machine import enqueue
        trial_id = str(item['item_id'])
        await enqueue(c, project, 'role_turn', 'skill_trial', dict(role_id=role, work_id='skill-trial:'+trial_id,
            decision_id=trial_id, appointment_id=data['appointment_id'], trial_sha=data['profile']['config_sha256'],
            exercise=data['exercise']))
        return
    if op == 'hire' and 'duties' in data:
        await asyncio.to_thread(publish_draft, settings, project, role, data['duties'])
    if op in ('hire', 'revise'):
        runtime = await asyncio.to_thread(approved_snapshot, settings, project, role, data['profile'])
    if op == 'hire':
        await c.execute('INSERT INTO core.pilot_roles(project_id,role_id,config_sha256,appointment,approved_runtime) VALUES (%s,%s,%s,%s,%s)',(project,role,data['profile']['config_sha256'],Jsonb(data['profile']),runtime))
        from assistant_kernel.core.machine import enqueue
        decision_id = str(item['item_id'])
        await enqueue(c, project, 'role_turn', 'first_assignment', {
            'decision_id': decision_id, 'role_id': role, 'work_id': 'appointment:' + decision_id,
            'required_skills': data.get('required_skills', []),
        })
    elif op == 'revise':
        await c.execute('UPDATE core.pilot_roles SET revision=revision+1,config_sha256=%s,appointment=%s,approved_runtime=%s WHERE project_id=%s AND role_id=%s',(data['profile']['config_sha256'],Jsonb(data['profile']),runtime,project,role))
    else:
        successor = data.get('successor')
        await c.execute('UPDATE core.pilot_roles SET revision=revision+1,active=false,successor=%s WHERE project_id=%s AND role_id=%s',(successor,project,role))
        for job in data['jobs']:
            await c.execute('''INSERT INTO core.role_job_transfers(project_id,job_id,original_entry,approved_spec,successor,decision_id)
                SELECT project_id,job_id,spec->>'entry',spec,%s,%s FROM core.jobs WHERE project_id=%s AND job_id=%s''',
                (successor,item['item_id'],project,job))
        transferred = data['work']
        if 'next_generation' in data:
            rotated = await one(c, '''UPDATE core.pilot_threads SET generation=%s,native_id=NULL,
                public_background=%s,shared_scope=%s WHERE project_id=%s AND generation=%s
                AND holder IS NULL AND NOT paused RETURNING generation''',
                (data['next_generation'],data['public_background'],data['shared_scope'],project,data['generation']))
            if not rotated:
                raise cards.StaleItem('Shared thread changed before rotation')
            transferred = [w for w in transferred if w['work_id'] in data['summary_work_ids']]
        for w in transferred:
            await c.execute('INSERT INTO core.role_transfers VALUES (%s,%s,%s,%s,%s,%s)',(project,role,w['work_id'],w['accepted_run'],successor,item['item_id']))


async def finish_trial(c, settings, run, result):
    """A completed trial can fail its business check without pausing the project thread."""
    from assistant_kernel.core.machine import notify
    inp, project = run['input'], run['project_id']
    decision = await one(c, '''SELECT proposal FROM core.personnel_decisions WHERE item_id=%s
        AND project_id=%s AND approved AND proposal->>'operation'='verify_skills' ''', (inp['decision_id'], project))
    proposal = (decision or {}).get('proposal', {})
    receipt = (result.get('pilot_receipt') or {}).get('work', {})
    passed = (proposal.get('role_id') == inp['role_id'] and proposal.get('appointment_id') == inp['appointment_id']
              and proposal['exercise'] == inp['exercise'] and proposal['profile']['config_sha256'] == inp['trial_sha']
              and result.get('outcome') == receipt.get('outcome') == 'completed'
              and result.get('summary') == receipt.get('summary') == proposal['expected_summary'])
    if passed:
        candidate = await asyncio.to_thread(profile, settings, project, inp['role_id'])
        passed = candidate == proposal['profile']
    if passed:
        appointment = dict(candidate, verified_appointment=inp['appointment_id'], verified_skills=proposal['required_skills'],
                           verification_run=str(run['run_id']), verification_decision=inp['decision_id'])
        runtime = await asyncio.to_thread(approved_snapshot, settings, project, inp['role_id'], candidate)
        updated = await one(c, '''UPDATE core.pilot_roles SET revision=revision+1,config_sha256=%s,appointment=%s,approved_runtime=%s
            WHERE project_id=%s AND role_id=%s AND active AND revision=%s AND config_sha256=%s
            AND appointment->'pending_skills'=%s RETURNING revision''', (inp['trial_sha'],Jsonb(appointment),runtime,project,
            inp['role_id'],proposal['previous']['revision'],proposal['previous']['config_sha256'],Jsonb(proposal['required_skills'])))
        passed = bool(updated)
    await notify(c, project, 'pm', '技能试做通过，已开放原首单。' if passed else '技能试做未通过，原首单继续等待。',
                 decision_id=inp['decision_id'], source_run=str(run['run_id']))
    return passed


STAGE_DUTIES = {
    'requirements': 'Clarify goals, boundaries and testable acceptance criteria. Deliver the task contract.',
    'design': 'Design implementation, dependencies and verification against the approved task contract.',
    'build': 'Implement approved text candidates and record changes and self-test evidence.',
    'review': 'Independently check an assigned design or review the locked candidate against approved design and validation evidence. Report findings.',
    'release': 'Prepare a release summary tied to the validated version. Kernel publishes after user approval.',
}


def install_stage_definitions(vault, project):
    """Bootstrap new file-delivery projects; preserve existing role folders including customizations."""
    import yaml
    written = []
    for role, duties in STAGE_DUTIES.items():
        folder = vault/'agents'/role
        if folder.resolve() != folder.absolute():
            raise ValueError('Stage directory must stay inside the project')
        folder.mkdir(parents=True, exist_ok=True)
        for name, body in [('role.md', duties+'\n'), ('config.yaml', yaml.safe_dump({
                'schema_version':'agent-config.v2','agent_id':role,'agent_key':f'project:{project}:{role}',
                'kind':'product','role':'role.md','status':'active','tools':[],
                'harness':{'context_policy':'max','timeout_seconds':1800}}))]:
            path = folder / name
            if path.exists() or path.is_symlink():
                continue
            with path.open('x', encoding='utf-8', newline='\n') as target:
                target.write(body)
            written.append((folder/name).relative_to(vault).as_posix())
    return written
