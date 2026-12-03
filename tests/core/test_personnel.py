"""Exercise staffing through real Supervisor returns, card clicks, role loader and PostgreSQL."""
import uuid
import pytest
from psycopg.types.json import Jsonb
from assistant_kernel.core import personnel, cards, machine
from assistant_kernel.core.db import one
from datetime import datetime, timezone


async def propose(k, **proposal):
    await k.receive('p1', role='supervisor', text='review staffing', chat_id='office', user_id='owner')
    run = await k.claim('control', run_types=('supervisor',))
    await k.complete(run, {'reply':'Proposal for the owner', 'propose_personnel':proposal})
    card = await k.card('p1')
    return card['items'][-1] if card else None


def spec(op, role=None, **kw):
    return {'operation':op, 'reason':'Separate weekly reporting responsibilities', 'shared_scope':'public weekly',
            **({'role_id':role,'first_task':'Review weekly V3','acceptance':'Identify A04 and A11'} if role else {}), **kw}


def employee(vault, role):
    d = vault/'agents'/role
    d.mkdir()
    (d/'config.yaml').write_text(f'schema_version: agent-config.v2\nagent_id: {role}\nagent_key: project:p1:{role}\nrole: role.md\ntools: []\n',encoding='utf-8')
    (d/'role.md').write_text('Check public weekly records',encoding='utf-8')


async def enrolled(k,vault):
    personnel.install_stage_definitions(vault,'p1')
    i = await propose(k, **spec('enroll',public_background='Synthetic weekly reports'))
    assert i and len(i['content']['data']['profiles']) == 6
    await k.act('p1',i['item_id'],'approve')


async def finish_first_assignment(kernel, item):
    decision = str(item['item_id'])
    run = await kernel.claim('worker', pilot_worker=True, run_types=('role_turn',))
    assert run['purpose'] == 'first_assignment' and run['input']['decision_id'] == decision
    data = item['content']['data']
    work = {'outcome':'completed', 'summary':'Weekly V3: A04 and A11'}
    await kernel.complete(run, {**work, 'pilot_receipt': {
        'native_id':run['pilot_binding']['native_id'] or 'first-weekly', 'generation':data['generation'],
        'config_sha256':data['profile']['config_sha256'], 'work':work}})
    async with kernel.db.tx() as c:
        rows = await (await c.execute('''SELECT w.accepted_run FROM core.runs r
            LEFT JOIN core.pilot_role_work w ON w.accepted_run=r.run_id AND w.role_id=%s AND w.work_id=%s
            WHERE r.input->>'decision_id'=%s''', (data['role_id'], 'appointment:'+decision, decision))).fetchall()
        assert rows == [{'accepted_run':run['run_id']}]


async def test_appointment_clicks_stale_reject_and_scope(kernel,project_files):
    await enrolled(kernel,project_files)
    employee(project_files,'analyst')
    i = await propose(kernel, **spec('hire','analyst'))
    await kernel.act('p1',i['item_id'],'reject')
    assert await kernel.claim('worker', pilot_worker=True, run_types=('role_turn',)) is None
    assert 'analyst' not in [r['role_id'] for r in await kernel.delivery_roles('p1')]
    i = await propose(kernel, **spec('hire','analyst'))
    await kernel.act('p1',i['item_id'],'approve',external_event_id='click-hire')
    assert await kernel.act('p1',i['item_id'],'approve',external_event_id='click-hire') == {'action':'duplicate'}
    await finish_first_assignment(kernel,i)
    i = await propose(kernel, **spec('revise','analyst'))
    path = project_files/'agents/analyst/role.md'
    path.write_text('New public reporting duty',encoding='utf-8')
    with pytest.raises(cards.StaleItem):
        await kernel.act('p1',i['item_id'],'approve')
    await kernel.act('p1',i['item_id'],'reject')
    i = await propose(kernel, **spec('revise','analyst'))
    await kernel.act('p1',i['item_id'],'approve')
    async with kernel.db.tx() as c:
        r = await one(c,"SELECT revision,appointment FROM core.pilot_roles WHERE role_id='analyst'")
        assert r['revision']==2 and r['appointment']['duties']=='New public reporting duty'
        with pytest.raises(ValueError,match='incompatible'):
            await personnel.preview(c,kernel.settings,'p1',spec('revise','analyst',shared_scope='less data'))


async def test_merge_preserves_author_and_routes_only_approved_job(kernel,project_files):
    await enrolled(kernel,project_files)
    for role in ('analyst','editor'):
        employee(project_files,role)
        i = await propose(kernel,**spec('hire',role))
        await kernel.act('p1',i['item_id'],'approve')
        await finish_first_assignment(kernel,i)
    job = {'project_id':'p1','job_id':'weekly','kind':'job','spec':{'id':'weekly','type':'agent','entry':'agents/analyst'}}
    async with kernel.db.tx() as c:
        rid = uuid.uuid4()
        await c.execute("INSERT INTO core.runs(project_id,run_id,run_type,status) VALUES ('p1',%s,'job','succeeded')",(rid,))
        await c.execute("INSERT INTO core.pilot_role_work VALUES ('p1','analyst','job:weekly',%s,%s)",(rid,Jsonb({'summary':'V3'})))
        await c.execute("INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha,status) VALUES ('p1','weekly','job',%s,'abc','enabled')",(Jsonb(job['spec']),))
    i=await propose(kernel,**spec('merge','analyst',successor='editor'))
    await kernel.act('p1',i['item_id'],'approve')
    async with kernel.db.tx() as c:
        original = await one(c,'SELECT role_id,accepted_run FROM core.pilot_role_work WHERE accepted_run=%s',(rid,))
        assert original=={'role_id':'analyst','accepted_run':rid}
        assert (await one(c,'SELECT successor FROM core.role_transfers WHERE original_run=%s',(rid,)))['successor']=='editor'
        queued=await machine.enqueue_job(c,job,datetime.now(timezone.utc),manual=True,mutex_key='weekly')
        changed={**job,'spec':{**job['spec'],'prompt':'different'}}
        assert (await machine.enqueue_job(c,changed,datetime.now(timezone.utc),manual=True,mutex_key='weekly'))['refused']=='retired_role'
    run=await kernel.claim('worker',pilot_worker=True)
    assert run['run_id']==queued['run_id'] and kernel.pilot_assignment(run)==('editor','job:weekly')


def test_bootstrap_keeps_custom_stage(tmp_path):
    assert len(personnel.install_stage_definitions(tmp_path,'p1')) == 10
    custom=tmp_path/'agents'/'build'/'role.md'
    custom.write_text('Published custom duties',encoding='utf-8')
    assert personnel.install_stage_definitions(tmp_path,'p1') == []
    assert custom.read_text('utf-8') == 'Published custom duties'


async def test_narrow_merge_pins_summary_and_rotates_only_after_approval(kernel,project_files):
    await enrolled(kernel,project_files)
    for role in ('analyst','editor'):
        employee(project_files,role)
        item = await propose(kernel,**spec('hire',role))
        await kernel.act('p1',item['item_id'],'approve')
        await finish_first_assignment(kernel,item)
    rid = uuid.uuid4()
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.pilot_threads SET native_id='old-weekly' WHERE project_id='p1'")
        await c.execute("INSERT INTO core.runs(project_id,run_id,run_type,status,result) VALUES ('p1',%s,'job','succeeded',%s)", (rid,Jsonb({'pilot_receipt':{'generation':1}})))
        await c.execute("INSERT INTO core.pilot_role_work VALUES ('p1','analyst','job:weekly',%s,%s)",(rid,Jsonb({'summary':'V3','detail':'old-detail'})))
    change = spec('merge','analyst',successor='editor',shared_scope='summary only',summary_work_ids=['job:weekly'],public_background='Approved summaries only')
    item = await propose(kernel,**change)
    assert item['content']['data']['materials']==[{'work_id':'job:weekly','source_run':str(rid),'summary':'V3'}]
    assert 'old-detail' not in item['content']['message']
    await kernel.act('p1',item['item_id'],'reject')
    item = await propose(kernel,**change)
    async with kernel.db.tx() as c:
        assert (await one(c,"SELECT native_id FROM core.pilot_threads WHERE project_id='p1'"))['native_id']=='old-weekly'
        await c.execute("UPDATE core.pilot_role_work SET receipt=jsonb_set(receipt,'{summary}',to_jsonb('V4'::text)) WHERE accepted_run=%s",(rid,))
    with pytest.raises(cards.StaleItem):
        await kernel.act('p1',item['item_id'],'approve')
    await kernel.act('p1',item['item_id'],'reject')
    item = await propose(kernel,**change)
    await kernel.act('p1',item['item_id'],'approve')
    async with kernel.db.tx() as c:
        assert await one(c,"SELECT native_id,generation,shared_scope FROM core.pilot_threads WHERE project_id='p1'")=={'native_id':None,'generation':2,'shared_scope':'summary only'}
        assert (await one(c,'SELECT role_id,receipt FROM core.pilot_role_work WHERE accepted_run=%s',(rid,)))['receipt']['detail']=='old-detail'


async def test_failed_revision_keeps_approved_runtime(kernel, project_files, tmp_path, fake_harness):
    from assistant_kernel.core.dispatch import ExecutionContext
    from assistant_kernel.core.executors.job import execute_pilot_turn

    role = 'weekly_checker'
    await enrolled(kernel, project_files)
    employee(project_files, role)
    duties = project_files/'agents'/role/'role.md'
    v1 = duties.read_text('utf-8')
    hire = await propose(kernel, **spec('hire', role))
    await kernel.act('p1', hire['item_id'], 'approve')
    public = tmp_path/'public'
    public.mkdir()
    briefs = {}
    ctx = ExecutionContext(kernel, {'settings': kernel.settings, 'pilot_public_root': public,
                                    'pilot_harness': fake_harness, 'pilot_briefs': briefs})

    async def finish(expected, excluded, work_id, sha):
        run = await kernel.claim('pilot', pilot_worker=True)
        briefs[str(run['run_id'])] = 'Report the weekly count.'
        fake_harness.script('supervisor', {'outcome': 'completed', 'summary': 'Weekly count: 10'})
        result = await execute_pilot_turn(run, ctx)
        assert expected in fake_harness.calls[-1].prompt and excluded not in fake_harness.calls[-1].prompt
        assert result['config_sha256'] == sha
        await kernel.complete(run, result)
        async with kernel.db.tx() as c:
            saved = await one(c, 'SELECT accepted_run FROM core.pilot_role_work WHERE project_id=%s AND role_id=%s AND work_id=%s', ('p1',role,work_id))
            assert saved == {'accepted_run':run['run_id']}

    first_sha = hire['content']['data']['profile']['config_sha256']
    candidate = 'Edited candidate duties for the weekly checker'
    await finish(v1, candidate, 'appointment:'+str(hire['item_id']), first_sha)
    duties.write_text('Proposed V2', encoding='utf-8')
    revision = await propose(kernel, **spec('revise',role))
    duties.write_text(candidate, encoding='utf-8')
    with pytest.raises(cards.StaleItem):
        await kernel.act('p1', revision['item_id'], 'approve')

    job = {'project_id':'p1','job_id':'weekly','kind':'job','spec':{'id':'weekly','type':'agent','entry':'agents/'+role}}
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha,status) VALUES ('p1','weekly','job',%s,'test','enabled')", (Jsonb(job['spec']),))
        await machine.enqueue_job(c, job, datetime.now(timezone.utc), manual=True, mutex_key='weekly')
    await finish(v1, candidate, 'job:weekly', first_sha)
    assert duties.read_text('utf-8') == candidate
    await kernel.act('p1', revision['item_id'], 'reject')
    fresh = await propose(kernel, **spec('revise',role))
    await kernel.act('p1',fresh['item_id'],'approve')
    async with kernel.db.tx() as c:
        await machine.enqueue_job(c, job, datetime.now(timezone.utc), manual=True, mutex_key='weekly')
    await finish(candidate, v1, 'job:weekly', fresh['content']['data']['profile']['config_sha256'])
