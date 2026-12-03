import json

import pytest

from assistant_kernel.core import cards, machine, role_versions, skills
from assistant_kernel.core.executors.common import effective_tools, READ_ONLY_TOOLS
from assistant_kernel.core.executors.job import load_product_agent, parse_agent_result
from .test_personnel import employee


def test_employee_inherits_rules_and_pinned_lessons(kernel_settings, project_files):
    employee(project_files, 'analyst')
    folder = skills.agent_skill_dir(project_files, 'analyst') / 'reporting'
    refs = folder / 'references'
    refs.mkdir(parents=True)
    (folder / 'SKILL.md').write_text('---\nname: reporting\nmetadata:\n  version: 1\n  load: {on_demand: true}\n---\nRead the accepted reporting lesson.\n')
    lesson = refs / 'weekly.md'
    lesson.write_text('Work A: use fiscal weeks. Valid for the weekly report.')
    original = load_product_agent(kernel_settings, 'p1', 'analyst')
    assert 'employee-operating-rules@1' in original.skill_labels
    approved = role_versions.capture(kernel_settings, 'p1', original)
    lesson.write_text('Unapproved change')
    fresh = role_versions.restore(approved)
    packet = role_versions.skill_reference_packet(fresh.selected_skill_paths)
    assert any('Work A: use fiscal weeks.' in f['text'] for f in packet)
    assert not any('Unapproved change' in f['text'] for f in packet)
    assert load_product_agent(kernel_settings, 'p1', 'analyst').config_sha256 != original.config_sha256
    assert 'get_credential' not in effective_tools(READ_ONLY_TOOLS, [])


def test_employee_credential_marker_survives_supervisor_rewording():
    request = {'key':'quote_feed','service':'quotes','purpose':'read-only feed'}
    result = parse_agent_result(json.dumps({'outcome':'needs_pm','question':'Access needed',
        'progress':'Checked feed','credential_request':request}))
    q = {'id':'access','text':'Project credential','credential':result['credential_request']}
    item = machine._supervisor_item({'task_id':'T', 'kind':'delivery'},
        {'reason':'pm_questions','pm_questions':[q]}, {'decision':'relay_pm_questions',
        'questions':[{'id':'access','text':'Plain input','covers':['access']}]})
    assert item['content']['questions'] == [q]


async def test_external_wait_keeps_card_until_revision(kernel, sim):
    await kernel.receive('p1', role='pm', text='Check receipt')
    condition = 'Need approved feed receipt'
    sim.script('supervisor:evaluate', {'decision':'wait_for_receipt','condition':condition})
    evaluation = await sim.step()
    card = await sim.item('p1')
    for _ in range(2):
        with pytest.raises(ValueError, match='Use revise'):
            await kernel.act('p1',card['item_id'],'submit',{'answers':{'receipt_run':str(evaluation['run_id'])}})
        assert (await sim.item('p1'))['item_id'] == card['item_id']
        assert await kernel.claim('worker') is None
    await kernel.act('p1',card['item_id'],'revise',{'text':'Proceed with offline implementation only'})
    resumed = await kernel.claim('worker')
    assert resumed['run_type'] == 'supervisor' and resumed['input']['reason'] == 'revise'
    assert resumed['input']['unanswered'] == [condition]
    assert resumed['input']['text'] == 'Proceed with offline implementation only'
    assert await kernel.claim('pm', run_types=('pm_turn',)) is None


async def test_wait_accepts_only_passing_current_candidate_once(kernel, sim):
    from psycopg.types.json import Jsonb
    from assistant_kernel.core.db import one
    tid = (await kernel.receive('p1', role='pm', text='Check receipt'))['task_id']
    bundle = 'a' * 64
    docs = {'implementation_report':{'bundle_sha':bundle}, 'validation':{'passed':True,'bundle_sha':bundle}}
    async with kernel.db.tx() as c:
        await c.execute('UPDATE core.tasks SET documents=documents || %s WHERE task_id=%s',(Jsonb(docs),tid))
    sim.script('supervisor:evaluate', {'decision':'wait_for_receipt','condition':'Candidate validation',
                                       'receipt_kind':'candidate_validation','bundle_sha':bundle})
    evaluation = await sim.step()
    card = await sim.item('p1')
    receipts = []
    async with kernel.db.tx() as c:
        for version, passed in [('b'*64, True), (bundle, False), (bundle, True)]:
            receipt = await one(c, '''INSERT INTO core.runs(project_id,task_id,run_type,status,ended_at,input,result)
                VALUES ('p1',%s,'validation','succeeded',now(),%s,%s) RETURNING run_id''',
                (tid,Jsonb({'bundle_sha':version}),Jsonb({'passed':passed})))
            receipts.append(str(receipt['run_id']))
    for invalid in [str(evaluation['run_id']), *receipts[:2]]:
        with pytest.raises(ValueError, match='passing validation run'):
            await kernel.act('p1',card['item_id'],'submit',{'answers':{'receipt_run':invalid}})
        assert await kernel.claim('worker') is None
    await kernel.act('p1',card['item_id'],'submit',{'answers':{'receipt_run':receipts[-1]}},external_event_id='one')
    assert await kernel.act('p1',card['item_id'],'submit',external_event_id='one') == {'action':'duplicate'}
    resumed = await kernel.claim('worker')
    assert resumed['run_type'] == 'supervisor' and resumed['input']['answers']['receipt_run'] == receipts[-1]
    async with kernel.db.tx() as c:
        count = await one(c,"SELECT count(*) AS n FROM core.runs WHERE task_id=%s AND status IN ('queued','running')",(tid,))
        assert count['n'] == 1


async def test_fixed_role_upgrade_requires_approval(kernel, project_files):
    from assistant_kernel.core import personnel
    from assistant_kernel.core.db import one
    from .test_personnel import enrolled, propose, spec
    await enrolled(kernel, project_files)
    role_path = project_files / 'agents/build/role.md'
    async with kernel.db.tx() as c:
        previous = await one(c, "SELECT config_sha256, approved_runtime FROM core.pilot_roles WHERE project_id='p1' AND role_id='build'")
        assert previous['approved_runtime']['role_text'] == role_path.read_text('utf-8')
        await c.execute("UPDATE core.pilot_roles SET approved_runtime=NULL WHERE project_id='p1' AND role_id='build'")
    role_path.write_text('Build with the revised evidence rules.', 'utf-8')
    item = await propose(kernel, **spec('revise', 'build'))
    await kernel.act('p1', item['item_id'], 'approve')
    async with kernel.db.tx() as c:
        current = await one(c, "SELECT revision,config_sha256,approved_runtime FROM core.pilot_roles WHERE project_id='p1' AND role_id='build'")
    assert current['revision'] == 2 and current['config_sha256'] != previous['config_sha256']
    assert current['approved_runtime']['role_text'] == role_path.read_text('utf-8')
    assert 'employee-operating-rules@1' in current['approved_runtime']['skill_labels']


async def test_scheduled_credential_handoff_records_reference(kernel, kernel_settings):
    from datetime import datetime, timezone
    from psycopg.types.json import Jsonb
    from assistant_kernel.core import credentials
    from assistant_kernel.core.db import one
    spec = {'type':'agent', 'entry':'agents/analyst', 'prompt':'Read quotes', 'post_result':'supervisor'}
    async with kernel.db.tx() as c:
        job = await one(c, "INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha) VALUES ('p1','quotes','job',%s,'test') RETURNING *", (Jsonb(spec),))
        await machine.enqueue_job(c, job, datetime.now(timezone.utc), manual=False, mutex_key='job:p1:quotes')
    run = await kernel.claim('test-worker',run_types=('job',))
    await kernel.complete(run,parse_agent_result(json.dumps({'outcome':'needs_pm','question':'Quote feed access',
        'progress':'Ready','credential_request':{'key':'quote_feed','service':'quotes','purpose':'read quotes'}})))
    item = (await kernel.card('p1'))['items'][0]
    assert item['content']['questions'][0]['credential']['key'] == 'quote_feed'
    fixture_value = 'synthetic-credential-for-this-test'
    reply = await kernel.act('p1',item['item_id'],'submit',{'answers':{'decision':fixture_value}})
    task = await kernel.get_task(reply['task_id'])
    assert 'saved as project credential quote_feed' in task['goal'] and fixture_value not in task['goal']
    assert credentials.get(kernel_settings.data_root/'vaults/p1','quote_feed')['value'] == fixture_value
    async with kernel.db.tx() as c:
        assert not await one(c, 'SELECT 1 FROM core.messages WHERE position(%s in body::text)>0',(fixture_value,))


async def test_approved_skill_in_fresh_and_resumed_requests(kernel, project_files, tmp_path, fake_harness):
    """Exercise the request boundary, including approval of a changed or withdrawn lesson."""
    from datetime import datetime, timezone
    from hashlib import sha256
    from pathlib import Path

    from psycopg.types.json import Jsonb
    from assistant_kernel.core.dispatch import ExecutionContext
    from assistant_kernel.core.executors.job import execute_pilot_turn
    from .test_personnel import enrolled, propose, spec

    await enrolled(kernel, project_files)
    role = 'analyst'
    employee(project_files, role)
    folder = skills.agent_skill_dir(project_files, role) / 'reporting'
    lesson = folder / 'references' / 'weekly.md'
    lesson.parent.mkdir(parents=True)
    (folder / 'SKILL.md').write_text(
        '---\nname: reporting\nmetadata:\n  version: 1\n  load: {on_demand: true}\n---\n'
        'Use the approved weekly reporting reference when present.\n', encoding='utf-8')
    original = 'Group by fiscal week starting on Saturday.'
    revised = 'Group by settlement week starting on Wednesday.'
    lesson.write_text(original, encoding='utf-8')

    async def approve(operation):
        item = await propose(kernel, **spec(operation, role))
        await kernel.act('p1', item['item_id'], 'approve')
        return item['content']['data']['profile']['config_sha256']

    initial_sha = await approve('hire')
    root = tmp_path / 'public'
    root.mkdir()
    ctx = ExecutionContext(kernel, {'settings': kernel.settings, 'pilot_public_root': root,
                                    'pilot_harness': fake_harness, 'team_project': 'p1'})
    job = {'project_id': 'p1', 'job_id': 'weekly', 'kind': 'job',
           'spec': {'id': 'weekly', 'type': 'agent', 'entry': 'agents/analyst', 'prompt': 'Prepare weekly totals.', 'timezone': 'UTC'}}
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha) VALUES ('p1','weekly','job',%s,'test')",
                        (Jsonb(job['spec']),))

    async def dispatch_weekly():
        async with kernel.db.tx() as c:
            return await machine.enqueue_job(c, job, datetime.now(timezone.utc), manual=True, mutex_key='weekly')

    async def check_turn(expected_text, expected_sha, *, queued=None, previous=None):
        run = await kernel.claim('pilot', pilot_worker=True)
        if queued is None:
            assert run['purpose'] == 'first_assignment'
        else:
            assert run['run_id'] == queued['run_id']
        fake_harness.script('supervisor', {'outcome': 'completed', 'summary': 'Weekly totals prepared.'})
        result = await execute_pilot_turn(run, ctx)
        call = fake_harness.calls[-1]
        if queued is None:
            assert call.physical_session_id is None
        if previous is not None:
            assert call.physical_session_id == previous
        assert result['config_sha256'] == expected_sha
        assert call.cwd == root / role
        for text in (original, revised):
            assert (text in call.prompt) == (text == expected_text)
        pinned, = [Path(p) for p in call.selected_skill_paths if Path(p).parent.name == 'reporting']
        assert pinned != folder / 'SKILL.md' and str(folder / 'SKILL.md') in call.disabled_skill_paths
        pinned_lesson = pinned.parent / 'references' / 'weekly.md'
        if expected_text is None:
            assert not pinned_lesson.exists()
            assert 'reporting/references/weekly.md' not in call.prompt
        else:
            digest = sha256(expected_text.encode('utf-8')).hexdigest()
            assert pinned_lesson.read_text('utf-8') == expected_text
            assert digest in call.prompt and 'reporting/references/weekly.md' in call.prompt
        await kernel.complete(run, result)
        return result['session_id']

    # A live edit must reach neither the initial request nor its continuation before approval.
    lesson.write_text(revised, encoding='utf-8')
    session = await check_turn(original, initial_sha)
    await check_turn(original, initial_sha, queued=await dispatch_weekly(), previous=session)
    updated_sha = await approve('revise')
    assert updated_sha != initial_sha
    await check_turn(revised, updated_sha, queued=await dispatch_weekly())
    # Withdraw only the reference, leaving the parent skill installed.
    lesson.unlink()
    withdrawn_sha = await approve('revise')
    assert withdrawn_sha not in (initial_sha, updated_sha)
    await check_turn(None, withdrawn_sha, queued=await dispatch_weekly())
