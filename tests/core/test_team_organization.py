"""Exercise an unseeded role and a new question through ordinary PM triage."""
import pytest

from assistant_kernel.core import skills, stage_roles
from assistant_kernel.core.db import one
from assistant_kernel.core.dispatch import ExecutionContext
from assistant_kernel.core.executors.job import execute_pilot_turn, load_product_agent
from .test_personnel import enrolled


async def test_staff_view_is_current_read_only_and_bounded(kernel,project_files):
    from .test_gateway import GatewayConfig, ProjectChannels, FakeTransport, GatewayService
    gateway=GatewayService(kernel, GatewayConfig('g',frozenset({'owner'}),
        {'p1':ProjectChannels('p1','1','2')}),FakeTransport())
    assert 'right now' in await gateway.staff_text('p1')
    await enrolled(kernel,project_files)
    assert not await gateway.on_message(channel_id='1',user_id='stranger',message_id='m0',text='/staff')
    await gateway.on_message(channel_id='1',user_id='owner',message_id='m1',text='/staff')
    visible=gateway.transport.in_channel('1')[0]['text']
    assert 'revision' in visible and 'open assignments' in visible and 'Verified skills' in visible
    assert 'config_sha256' not in visible and str(project_files) not in visible
    assert not await kernel.active_task('p1') and not await kernel.claim('worker')
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.pilot_threads SET paused=true WHERE project_id='p1'")
    assert 'right now' in await gateway.staff_text('p1')


async def test_team_from_empty_position(kernel, project_files, sim, fake_harness, tmp_path):
    await enrolled(kernel, project_files)
    kernel.triage = True
    role = 'delivery_checker'
    draft = dict(role_id=role, duties='Check supplier delivery dates using calendar days.',
                 reason='Weekly supplier variance needs an owner.', first_task='Check Wednesday to Friday.',
                 acceptance='Report two days late.', required_skills=[])
    folder = project_files/'agents'/role
    await kernel.receive('p1', role='pm', text='We need weekly supplier variance checks.', chat_id='origin', user_id='owner')
    triage = await kernel.claim('control', run_types=('triage',))
    await kernel.complete(triage, dict(decision='staff_gap', staff_gap=draft))
    supervisor = await kernel.claim('control', run_types=('supervisor',))
    assert supervisor['input']['staff_gap'] == draft
    await kernel.complete(supervisor, dict(reply='Please review the appointment.',
        propose_personnel=dict(draft, operation='hire', shared_scope='public weekly')))
    item = (await kernel.card('p1'))['items'][-1]
    assert not folder.exists() and role not in [r['role_id'] for r in await kernel.staff_directory('p1')]
    await kernel.act('p1', item['item_id'], 'approve')
    root=tmp_path/'public'; root.mkdir()
    ctx=ExecutionContext(kernel,{'settings':kernel.settings,'pilot_public_root':root,'pilot_harness':fake_harness,'pilot_briefs':{}})
    first=await kernel.claim('pilot',pilot_worker=True)
    assert first['purpose']=='first_assignment' and first['input']['decision_id']==str(item['item_id'])
    fake_harness.script('supervisor',{'outcome':'completed','summary':'Two days late.'})
    await kernel.complete(first,await execute_pilot_turn(first,ctx))
    assert draft['first_task'] in fake_harness.calls[-1].prompt
    async with kernel.db.tx() as c:
        assert (await one(c,'SELECT accepted_run FROM core.pilot_role_work WHERE accepted_run=%s',(first['run_id'],))) is not None
    entry, = [r for r in await kernel.staff_directory('p1') if r['role_id']==role]
    assert entry['duties'].strip()==draft['duties']
    question='Monday was agreed, Wednesday was actual. How many days late?'
    await kernel.receive('p1',role='pm', text=question, chat_id='origin',user_id='owner')
    triage = await kernel.claim('control',run_types=('triage',))
    await kernel.complete(triage, {'decision':'ask_staff','ask_staff':{'role_id':role,'question':question}})
    run=await kernel.claim('pilot',pilot_worker=True)
    assert run['purpose']=='new_question' and run['input']['role_id']==role
    fake_harness.script('supervisor',{'outcome':'completed','summary':'Two calendar days late.'})
    await kernel.complete(run,await execute_pilot_turn(run,ctx))
    assert question in fake_harness.calls[-1].prompt and fake_harness.calls[-1].sandbox=='read-only'
    follow=await kernel.claim('control',run_types=('supervisor',))
    assert follow['input']['consulted_role']['consultation_run']==str(run['run_id'])
    await kernel.complete(follow,{'reply':'Two calendar days late.'})
    assert any(m['chat_id']=='origin' and m['body'].get('text')=='Two calendar days late.' for m in await sim.outbound('p1'))
    async with kernel.db.tx() as c:
        assert (await one(c,'SELECT accepted_run FROM core.pilot_role_work WHERE project_id=%s AND work_id=%s',('p1',run['input']['work_id'])))['accepted_run']==run['run_id']
        assert (await one(c,"SELECT count(*) AS n FROM core.personnel_decisions WHERE proposal->>'operation'='hire'"))['n']==1


async def test_all_five_load_own_method(kernel,project_files):
    from assistant_kernel.core import personnel
    personnel.install_stage_definitions(project_files,'p1')
    skills.install_templates(project_files,frozenset())
    for role in stage_roles.ROLES:
        config=load_product_agent(kernel.settings,'p1',role)
        method='stage-'+role+'-method'
        version = {'release': '1.0.0', 'review': '1.4.0', 'build': '1.4.0'}.get(role, '1.2.0')
        expected = ('employee-operating-rules@1', method+'@'+version)
        if role in ('design','build'):
            expected += ('assistant-mcp-design@1.6.0',)
        assert config.skill_labels == expected
        assert skills.parse(skills.agent_skill_dir(project_files,role)/method/'SKILL.md').body in config.skills_text


async def test_team_flow(kernel_settings, fake_harness, monkeypatch):
    import os
    import shutil
    from pathlib import Path
    from assistant_kernel.core.dispatch_main import build_dispatcher
    from assistant_kernel.core.executors.bootstrap import write_project_files
    from assistant_kernel.core import personnel
    from .sim import Sim

    project = 'kernel-v12-validation'
    monkeypatch.setenv('CORE_TEAM_PROJECT', project)
    vault = kernel_settings.data_root/'vaults'/project
    source = os.environ.get('VALIDATION_TEMPLATE_SOURCE')
    if source:
        origin = Path(source)
        vault.mkdir(parents=True)
        shutil.copyfile(origin/'project.yaml', vault/'project.yaml')
        for role in ('pm','supervisor'):
            shutil.copytree(origin/'agents'/role, vault/'agents'/role)
        if (origin/skills.OFFERED).is_file():
            (vault/skills.OFFERED).parent.mkdir(parents=True)
            shutil.copyfile(origin/skills.OFFERED, vault/skills.OFFERED)
    else:
        write_project_files(kernel_settings, dict(project_id=project, display_name='Test', purpose='Check routing'))
    folder = vault/'agents'/'requirements'
    folder.mkdir(exist_ok=True, parents=True)
    (folder/'role.md').write_text('Custom requirements duty', encoding='utf-8')
    for _ in range(2):
        skills.sync_templates(vault, skills.project_config(vault)['capabilities'], 'rollout')
    assert (folder/'role.md').read_text('utf-8') == 'Custom requirements duty'
    for role in stage_roles.ROLES:
        assert any(s.startswith(f'stage-{role}-method@') for s in personnel.profile(kernel_settings,project,role)['skills'])

    worker = build_dispatcher(kernel_settings, fake_harness)
    k = worker.kernel
    k.triage = True
    await k.ensure_project(project)

    async def turn(kind):
        run=await worker.claim_and_start()
        assert run and run['run_type']==kind
        await worker.drain()
        async with k.db.tx() as c:
            saved=await one(c,'SELECT status,error FROM core.runs WHERE run_id=%s',(run['run_id'],))
            assert saved['status']=='succeeded', saved
        return run

    async def approve():
        item=(await k.card(project))['items'][-1]
        await k.act(project,item['item_id'],'approve')
        return item['item_id']

    async def message(role,text):
        await k.receive(project,role=role,text=text,chat_id='validation-origin',user_id='owner')

    scope='Public synthetic supplier dates'
    await message('supervisor','Enroll the validation team')
    fake_harness.script('supervisor',dict(reply='Enrollment ready',propose_personnel=dict(operation='enroll',reason='Test',shared_scope=scope,public_background=scope)))
    await turn('supervisor')
    await approve()
    draft=dict(role_id='delivery_checker',duties='Check supplier calendars',reason='Weekly supplier variance needs an owner',first_task='Wed to Fri',acceptance='Two days late',required_skills=[])
    await message('pm','We need weekly supplier variance checks')
    fake_harness.script('triage',dict(decision='staff_gap',staff_gap=draft))
    await turn('triage')
    fake_harness.script('supervisor',dict(reply='Appointment ready',propose_personnel=dict(draft,operation='hire',shared_scope=scope)))
    await turn('supervisor')
    decision=await approve()
    fake_harness.script('supervisor',dict(outcome='completed',summary='Two days late'))
    first=await turn('role_turn')
    assert first['input']['decision_id']==str(decision)
    question='Monday to Thursday?'
    await message('pm',question)
    fake_harness.script('triage',dict(decision='ask_staff',ask_staff=dict(role_id='delivery_checker',question=question)))
    await turn('triage')
    assert 'delivery_checker' in fake_harness.calls[-1].prompt
    fake_harness.script('supervisor',dict(outcome='completed',summary='Three days late'))
    follow=await turn('role_turn')
    assert follow['input']['role_id']=='delivery_checker' and question in fake_harness.calls[-1].prompt
    fake_harness.script('supervisor',dict(reply='Three days late'))
    await turn('supervisor')
    assert any(m['chat_id']=='validation-origin' and m['body'].get('text')=='Three days late' for m in await Sim(k).outbound(project))
    async with k.db.tx() as c:
        for run in (first,follow):
            assert await one(c,'SELECT 1 FROM core.pilot_role_work WHERE project_id=%s AND accepted_run=%s',(project,run['run_id']))
    from assistant_kernel.core.team_mode import switch
    from .sim import next_step
    import pytest

    assert await switch(k, project, 'draining') == 'draining'
    assert not await k.staff_directory(project)
    k.triage = False
    await message('pm', 'Prepare a new daily report')
    fake_harness.script('supervisor', next_step('requirements', 'Clarify the daily report'))
    await turn('supervisor')
    card = (await k.card(project))['items'][-1]
    await k.act(project, card['item_id'], 'execute')
    async with k.db.tx() as c:
        pending = await one(c, "SELECT run_id FROM core.runs WHERE project_id=%s AND run_type='pm_turn' AND status='queued'", (project,))
    assert pending and await worker.claim_and_start() is None
    monkeypatch.delenv('CORE_TEAM_PROJECT')
    ordinary = build_dispatcher(kernel_settings, fake_harness)
    assert await ordinary.claim_and_start() is None
    assert await switch(k, project, 'legacy') == 'legacy'
    assert await switch(k, project, 'legacy') == 'legacy'
    fake_harness.script('pm', dict(outcome='completed', summary='Daily scope ready', questions=[],
        document=dict(kind='task_contract', markdown='# Daily report scope')))
    taken = await ordinary.claim_and_start()
    assert taken['run_id'] == pending['run_id'] and 'pilot_binding' not in taken
    await ordinary.drain()
    async with k.db.tx() as c:
        assert await one(c, 'SELECT status,attempt FROM core.runs WHERE run_id=%s',(taken['run_id'],)) == {'status':'succeeded','attempt':1}
        assert await one(c, 'SELECT accepted_run FROM core.pilot_role_work WHERE accepted_run=%s',(first['run_id'],)) == {'accepted_run':first['run_id']}
        assert await one(c, "SELECT count(*) AS n,max(attempt) AS attempts FROM core.runs WHERE purpose='first_assignment' AND input->>'decision_id'=%s",(str(decision),)) == {'n':1,'attempts':1}
    assert await switch(k, project, 'team') == 'team'
    assert 'delivery_checker' in {row['role_id'] for row in await k.staff_directory(project)}
    print('rollback PM',taken['run_id'],'appointment',decision,'first',first['run_id'])


async def test_normal_worker_takes_due_employee_job(kernel, project_files, fake_harness, monkeypatch, sim):
    from datetime import datetime, timedelta, timezone
    from assistant_kernel.core import jobs
    from assistant_kernel.core.dispatch_main import build_dispatcher
    from .test_personnel import employee, propose, spec, finish_first_assignment

    await enrolled(kernel, project_files)
    employee(project_files, 'analyst')
    card = await propose(kernel, **spec('hire', 'analyst'))
    await kernel.act('p1', card['item_id'], 'approve')
    await finish_first_assignment(kernel, card)
    monkeypatch.setenv('CORE_TEAM_PROJECT', 'p1')
    worker = build_dispatcher(kernel.settings, fake_harness)
    due = datetime.now(timezone.utc) + timedelta(minutes=5)
    job = dict(id='weekly', type='agent', entry='agents/analyst', prompt='Count public weekly exceptions.',
               timezone='UTC', schedule=dict(kind='interval', seconds=604800, anchor=due.isoformat()), post_result='pm')
    await jobs.apply_manifest(kernel, 'p1', 'test-manifest', {'jobs': [job], 'services': []})
    assert await jobs.schedule_jobs(kernel, now=due) == ['weekly']
    assert await jobs.schedule_jobs(kernel, now=due) == []
    fake_harness.script('supervisor', dict(outcome='completed', summary='Weekly exception count: 2'))
    run = await worker.claim_and_start()
    assert run and run['run_type'] == 'job' and run['pilot_binding']['native_id'] == 'first-weekly'
    await worker.drain()
    assert job['prompt'] in fake_harness.calls[-1].prompt and fake_harness.calls[-1].sandbox == 'read-only'
    async with kernel.db.tx() as c:
        assert await one(c, "SELECT accepted_run FROM core.pilot_role_work WHERE project_id='p1' AND role_id='analyst' AND work_id='job:weekly'") == {'accepted_run':run['run_id']}
        assert await one(c, 'SELECT status,attempt FROM core.runs WHERE run_id=%s',(run['run_id'],)) == {'status':'succeeded','attempt':1}
    assert sum('Weekly exception count: 2' in m['body'].get('text','') for m in await sim.outbound('p1')) == 1
    assert await worker.claim_and_start() is None


async def test_normal_worker_takes_pm_owned_operation(kernel, project_files, fake_harness, monkeypatch):
    from assistant_kernel.core.dispatch_main import build_dispatcher
    from .test_operations import start_operation

    await enrolled(kernel, project_files)
    monkeypatch.setenv('CORE_TEAM_PROJECT', 'p1')
    worker = build_dispatcher(kernel.settings, fake_harness)
    task = await start_operation(kernel, goal='Calculate the total for 1 and 2', chat_id='ops-origin', user_id='owner')
    def report(req):
        assert req.bounded_workspace and req.sandbox == 'workspace-write'
        assert 'get_credential' not in req.scoped_tools
        return dict(outcome='completed', summary='Total 3', document=dict(kind='operation_report', markdown='# Result\nTotal 3'))
    fake_harness.script('pm', report)
    run = await worker.claim_and_start()
    assert run and run['run_type'] == 'pm_turn' and run['task_id'] == task['task_id']
    await worker.drain()
    final = await kernel.get_task(task['task_id'])
    assert final['state'] == 'completed' and final['documents']['operation_report']['sha256']
    async with kernel.db.tx() as c:
        assert await one(c, 'SELECT status,attempt FROM core.runs WHERE run_id=%s',(run['run_id'],)) == {'status':'succeeded','attempt':1}
    assert await worker.claim_and_start() is None


@pytest.mark.parametrize('first_kind', ['pm_turn', 'job'])
async def test_operation_and_employee_share_project_slot(kernel, project_files, first_kind):
    from datetime import datetime, timedelta, timezone
    from assistant_kernel.core import jobs
    from .sim import pm, report
    from .test_operations import start_operation
    from .test_personnel import employee, finish_first_assignment, propose, spec

    await enrolled(kernel, project_files)
    employee(project_files, 'analyst')
    card = await propose(kernel, **spec('hire', 'analyst'))
    await kernel.act('p1', card['item_id'], 'approve')
    await finish_first_assignment(kernel, card)
    task = await start_operation(kernel)
    due = datetime.now(timezone.utc) + timedelta(minutes=5)
    job = dict(id='weekly', type='agent', entry='agents/analyst', prompt='Count exceptions.',
               timezone='UTC', schedule=dict(kind='interval', seconds=604800, anchor=due.isoformat()), post_result='pm')
    await jobs.apply_manifest(kernel, 'p1', 'test-manifest', {'jobs': [job], 'services': []})
    assert await jobs.schedule_jobs(kernel, now=due) == ['weekly']

    async def claim(kind):
        if kind == 'job':
            return await kernel.claim('employee', run_types=('job',), pilot_worker=True, team_project='p1')
        return await kernel.claim('control', run_types=('pm_turn',))

    async def finish(run):
        if run['run_type'] == 'pm_turn':
            assert run['task_id'] == task['task_id'] and 'pilot_binding' not in run
            result = pm('completed', report=report('operation_report', 'test-sha', operation_checked=True))
        else:
            binding = run['pilot_binding']
            work = dict(outcome='completed', summary='Weekly count: 2')
            result = {**work, 'pilot_receipt': dict(work=work, generation=binding['generation'],
                      native_id=binding['native_id'], config_sha256=card['content']['data']['profile']['config_sha256'])}
        await kernel.complete(run, result)

    second_kind = 'job' if first_kind == 'pm_turn' else 'pm_turn'
    first = await claim(first_kind)
    assert first and first['run_type'] == first_kind
    assert await claim(second_kind) is None
    await finish(first)
    second = await claim(second_kind)
    assert second and second['run_type'] == second_kind
    await finish(second)
    async with kernel.db.tx() as c:
        rows = await (await c.execute('''SELECT run_id,status,attempt,started_at,ended_at FROM core.runs
            WHERE run_id IN (%s,%s) ORDER BY started_at''', (first['run_id'], second['run_id']))).fetchall()
    assert [(row['run_id'], row['status'], row['attempt']) for row in rows] == [
        (first['run_id'], 'succeeded', 1), (second['run_id'], 'succeeded', 1)]
    assert rows[0]['ended_at'] <= rows[1]['started_at']


async def test_reader_parse_failure_only_releases_after_verified_exit(kernel, project_files, fake_harness, monkeypatch):
    import asyncio
    import sys
    import pytest
    from datetime import datetime, timedelta, timezone
    from assistant_kernel.core import jobs
    from assistant_kernel.core.dispatch_main import build_dispatcher
    from assistant_kernel.core.kernel import LeaseLost
    from assistant_kernel.harness.process_control import process_start_ticks
    from .test_personnel import employee, propose, spec, finish_first_assignment

    if not sys.platform.startswith('linux'):
        pytest.skip('Requires Linux process-group exit evidence')
    await enrolled(kernel, project_files)
    employee(project_files, 'analyst')
    card = await propose(kernel, **spec('hire', 'analyst'))
    await kernel.act('p1', card['item_id'], 'approve')
    await finish_first_assignment(kernel, card)
    monkeypatch.setenv('CORE_TEAM_PROJECT', 'p1')
    worker = build_dispatcher(kernel.settings, fake_harness)
    due = datetime.now(timezone.utc) + timedelta(minutes=5)
    spec_row = dict(id='weekly', type='agent', entry='agents/analyst', prompt='Count weekly exceptions.',
                    timezone='UTC', schedule=dict(kind='interval', seconds=3600, anchor=due.isoformat()), post_result='none')
    await jobs.apply_manifest(kernel, 'p1', 'test-manifest', {'jobs': [spec_row], 'services': []})
    original = fake_harness.run_turn
    async def with_exit(request):
        proc = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import sys;sys.stdin.read()',
                                                    start_new_session=True, stdin=asyncio.subprocess.PIPE)
        await request.process_started_callback(proc.pid, process_start_ticks(proc.pid))
        await proc.communicate(b'')
        return await original(request)
    monkeypatch.setattr(fake_harness, 'run_turn', with_exit)
    failed = None
    for index, output in enumerate(({}, {'outcome':'completed','summary':'Count: 2'}, {})):
        if index == 2:
            monkeypatch.setattr(fake_harness, 'run_turn', original)
        assert await jobs.schedule_jobs(kernel, now=due+timedelta(hours=index)) == ['weekly']
        fake_harness.script('supervisor', output)
        run = await worker.claim_and_start()
        assert run and run['run_type']=='job'
        await worker.drain()
        async with kernel.db.tx() as c:
            state = await one(c,'SELECT status,error FROM core.runs WHERE run_id=%s',(run['run_id'],))
            binding = await one(c,"SELECT paused,holder FROM core.pilot_threads WHERE project_id='p1'")
        assert state['status'] == ('succeeded' if index==1 else 'failed')
        assert binding['paused'] == (index==2)
        assert binding['holder'] == (run['run_id'] if index==2 else None)
        if index==0:
            failed=run
            assert state['error']['readonly_exit']['pgid']>0
        if index==1:
            with pytest.raises(LeaseLost):
                await kernel.complete(failed, {})

@pytest.mark.parametrize("result", ["completed", "failed", "cancelled", "unavailable"])
async def test_supervisor_checks_deployment_with_staff_before_parking(kernel, project_files, result, fake_harness, tmp_path):
    from psycopg.types.json import Jsonb
    from assistant_kernel.core import invariants
    from .test_personnel import employee, finish_first_assignment, propose, spec

    await enrolled(kernel, project_files)
    role = 'deployment_reader'
    employee(project_files, role)
    appointment = await propose(kernel, **spec('hire', role))
    await kernel.act('p1', appointment['item_id'], 'approve')
    await finish_first_assignment(kernel, appointment)
    started = await kernel.receive('p1', role='pm', text='Verify the callbacks and read-only positions.',
                                   user_id='owner', chat_id='origin')
    task_id = started['task_id']
    # Start replay at the completed Build evaluation, before the historical 17:58 wait decision.
    original = {'reason': 'pm_completed', 'summary': 'Two real callbacks. No private GET. No host view.'}
    async with kernel.db.tx() as conn:
        docs = {'implementation_report': {'sha256': 'report-revision', 'bundle_sha': 'unvalidated-V9'}}
        await conn.execute("UPDATE core.tasks SET stage='build',documents=documents || %s WHERE task_id=%s",
                           (Jsonb(docs), task_id))
        await conn.execute("UPDATE core.runs SET input=%s WHERE task_id=%s AND purpose='evaluate'",
                           (Jsonb(original), task_id))
    supervisor = await kernel.claim('control', run_types=('supervisor',))
    brief = 'Candidate V9: check the approved mount and effective read access; return metadata only.'
    selected = 'retired_reader' if result == 'unavailable' else role
    await kernel.complete(supervisor, {'decision':'ask_staff', 'ask_staff':{'role_id':selected,'question':brief}})
    async with kernel.db.tx() as conn:
        assert await invariants.violations(conn) == []
    if result == 'unavailable':
        resumed = await kernel.claim('control', run_types=('supervisor',))
        assert resumed['input']['consulted_role'] == {'role_id':selected, 'outcome':'unavailable'}
        return
    lookup = await kernel.claim('employee', pilot_worker=True, run_types=('role_turn',))
    assert lookup['task_id'] == supervisor['task_id'] and lookup['input']['shared_question'] == brief
    assert lookup['input']['stage_basis']['candidate_sha'] == 'unvalidated-V9'
    assert 'summary' not in lookup['input']
    if result == 'cancelled':
        await kernel.cancel_task(task_id)
    if result == 'failed':
        await kernel.fail(lookup, {'type':'unavailable'}, retryable=False)
    else:
        work = {'outcome':'completed','summary':'Mount and runtime identity match. No account query performed.'}
        public = tmp_path/'public'
        public.mkdir()
        ctx = ExecutionContext(kernel, {'settings':kernel.settings, 'pilot_public_root':public,
                               'pilot_harness':fake_harness,'pilot_briefs':{}})
        fake_harness.script('supervisor', work)
        output = await execute_pilot_turn(lookup,ctx)
        prompt = fake_harness.calls[-1].prompt
        assert brief in prompt and 'unvalidated-V9' in prompt and original['summary'] not in prompt
        await kernel.complete(lookup, output)
    resumed = await kernel.claim('control', run_types=('supervisor',))
    if result == 'cancelled':
        assert resumed is None and (await kernel.get_task(task_id))['state'] == 'cancelled'
        return
    assert resumed['purpose'] == 'evaluate' and resumed['task_id'] == supervisor['task_id']
    assert resumed['input']['summary'] == original['summary']
    evidence = resumed['input']['consulted_role']
    assert evidence['role_id'] == role
    if result == 'completed':
        assert evidence['report'] == work['summary']
        assert evidence['stage_basis'] == lookup['input']['stage_basis']
    else:
        assert evidence['outcome'] == 'unavailable'
    async with kernel.db.tx() as conn:
        assert await invariants.violations(conn) == []
