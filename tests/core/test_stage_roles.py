from types import SimpleNamespace

import pytest


@pytest.mark.parametrize('role', ['requirements', 'design', 'build'])
@pytest.mark.parametrize('extra', [{}, {'markdown': '  '}, {'markdown': {'text': 'body'}}])
def test_completed_stage_requires_markdown_field(role, extra):
    work = {'outcome': 'completed', 'summary': 'Ready', stage_roles.DOCUMENTS[role]: 'body', **extra}
    with pytest.raises(stage_roles.InvalidStageReceipt, match='"markdown" must be a nonempty string'):
        stage_roles.require_document_body(role, work)
    assert '"markdown"' in stage_roles.output_contract(role)
    stage_roles.require_document_body(role, {**work, 'markdown': 'Complete weekly report'})

from assistant_kernel.core import stage_roles
from assistant_kernel.core.dispatch import ExecutionContext
from assistant_kernel.core.executors import job
from assistant_kernel.core.executors.delivery import execute_validation
from .sim import next_step


@pytest.fixture
async def formal_stage_context(kernel, fake_harness, tmp_path, monkeypatch):
    sha = 'b' * 64
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,stage_roles) VALUES ('p1','shared','weekly',true,true)")
        for role in stage_roles.ROLES:
            (tmp_path/'public'/role).mkdir(parents=True)
            await c.execute('INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES (%s,%s,%s)', ('p1',role,sha))
    def config(settings, project, role):
        return SimpleNamespace(agent_id=role, config_sha256=sha, role_text=role, skills_text='', model='test',
            provider='openai', timeout_seconds=60, reasoning_effort=None, model_context_window_tokens=None,
            model_auto_compact_token_limit=None, selected_skill_paths=(), disabled_skill_paths=())
    monkeypatch.setattr(job, 'load_product_agent', config)
    return ExecutionContext(kernel, {'settings':kernel.settings, 'pilot_public_root':tmp_path/'public', 'pilot_harness':fake_harness})


@pytest.mark.parametrize('fault', [None, 'content', 'expected_sha256', 'finding', 'validation_sha', 'return_to'])
async def test_formal_stage_calls_share_one_thread_and_require_release_click(kernel, sim, fake_harness, formal_stage_context, fault):
    ctx = formal_stage_context
    tid = (await kernel.receive('p1', role='pm', text='Prepare weekly report'))['task_id']
    for role in stage_roles.ROLES:
        sim.script('supervisor:evaluate', next_step(role, 'Prepare weekly report'))
        await sim.step()
        if role != 'release':
            card = await sim.item('p1')
            await kernel.act('p1', card['item_id'], 'execute')
        else:
            assert await sim.item('p1') is None
        run = await kernel.claim('stage-worker', pilot_worker=True)
        inp = run['input']
        assert kernel.pilot_assignment(run) == (role, str(tid))
        work = {'summary':role + ' done', 'outcome':'completed', 'markdown':'Weekly V3 '+role}
        if role == 'build':
            work['changes'] = [{'path':'weekly.txt','expected_sha256':None,'content':'V3'}]
        if role == 'review':
            work['review'] = dict(inp['pilot_review_basis'], finding='Weekly V3 verified', verdict='pass')
        if role == 'release':
            work.update(inp['release_item']['content']['data'], validation_sha=inp['stage_basis']['validation_sha'])
        repairing = ((role == 'build' and fault in ('content', 'expected_sha256')) or
                     (role == 'review' and fault in ('finding', 'validation_sha', 'return_to')))
        if repairing:
            from copy import deepcopy
            bad = deepcopy(work)
            if role == 'build':
                bad['changes'].insert(0, {'path': 'abandoned.txt', 'content': 'draft', 'expected_sha256': None})
                if fault == 'content':
                    del bad['changes'][1][fault]
                else:
                    bad['changes'][1][fault] = 'a' * 64
            elif fault == 'finding':
                del bad['review'][fault]
            elif fault == 'return_to':
                bad['review'].update(verdict='rework', return_to='design')
            else:
                bad['review'][fault] = 'a' * 64
            fake_harness.script('supervisor', bad)
            await kernel.complete(run, await job.execute_pilot_turn(run, ctx))
            assert (await sim.task(tid))['stage'] == role
            assert stage_roles.DOCUMENTS[role] not in (await sim.task(tid))['documents']
            assert await sim.item('p1') is None
            await sim.assert_consistent()
            run = await kernel.claim('stage-worker', pilot_worker=True)
            assert kernel.pilot_assignment(run) == (role, str(tid))
            assert run['input']['stage_assignment'] == inp['stage_assignment']
            assert run['input']['instruction'] == inp['instruction']
        fake_harness.script('supervisor', work)
        result = await job.execute_pilot_turn(run, ctx)
        call = fake_harness.calls[-1]
        if repairing:
            assert fault in run['input']['stage_receipt_error']['message']
            assert run['input']['stage_receipt_error']['message'] in call.prompt
        assert call.cwd.name == role and call.sandbox == 'read-only'
        if role in ('requirements', 'review'):
            assert call.physical_session_id is None
        else:
            assert call.physical_session_id == previous_native
        if role == 'review':
            assert call.generation_workspace_only and '"text": "V3"' in call.prompt
        previous_native = result['session_id']
        await kernel.complete(run, result)
        async with kernel.db.tx() as c:
            saved = await (await c.execute('SELECT status,error FROM core.runs WHERE run_id=%s',(run['run_id'],))).fetchone()
            assert saved['status'] == 'succeeded', saved
            accepted = await (await c.execute('SELECT accepted_run FROM core.pilot_role_work WHERE role_id=%s',(role,))).fetchone()
            assert accepted['accepted_run'] == run['run_id']
        if role in stage_roles.DOCUMENTS:
            task = await sim.task(tid)
            assert task['documents'][stage_roles.DOCUMENTS[role]]['role_id'] == role
        if role == 'build':
            check = await kernel.claim('validator',run_types=('validation',))
            checked = await execute_validation(check,ctx)
            assert checked['passed'], checked
            await kernel.complete(check,checked)
        await sim.assert_consistent()
    card = await sim.item('p1')
    assert card['content']['data']['coordination_run'] == str(run['run_id'])
    assert 'release done' in card['content']['message']
    assert await kernel.claim('publisher',run_types=('publish',)) is None
    await kernel.act('p1',card['item_id'],'approve')
    publication = await kernel.claim('publisher',run_types=('publish',))
    assert publication['input']['bundle_sha'] == card['content']['data']['bundle_sha']


async def test_rework_reviews_sealed_versions_and_rejects_stale_pass(kernel, sim, fake_harness, formal_stage_context):
    import json
    from assistant_kernel.core.db import one

    ctx = formal_stage_context
    tid = (await kernel.receive('p1', role='pm', text='Prepare a weekly report starting on Saturday'))['task_id']

    async def assign(role):
        sim.script('supervisor:evaluate', next_step(role, 'Continue weekly report'))
        await sim.step()
        await kernel.act('p1', (await sim.item('p1'))['item_id'], 'execute')
        run = await kernel.claim('stage-worker', pilot_worker=True)
        assert kernel.pilot_assignment(run) == (role, str(tid))
        return run

    async def submit(run, work):
        fake_harness.script('supervisor', work)
        await kernel.complete(run, await job.execute_pilot_turn(run, ctx))
        await sim.assert_consistent()

    for role in ('requirements', 'design'):
        await submit(await assign(role), {'outcome': 'completed', 'summary': role, 'markdown': 'Use fiscal weeks.'})

    async def build(start, required_finding=None):
        run = await assign('build')
        def implement(request):
            if required_finding:
                assert required_finding in request.prompt
            return {'outcome': 'completed', 'summary': 'Weekly report ready', 'markdown': 'Updated reporting rules.',
                    'changes': [{'path': 'weekly.txt', 'content': f'week_start={start}', 'expected_sha256': None}]}
        await submit(run, implement)
        validation = await kernel.claim('validator', run_types=('validation',))
        checked = await execute_validation(validation, ctx)
        assert checked['passed'], checked
        await kernel.complete(validation, checked)
        return (await sim.task(tid))['documents']['implementation_report']['bundle_sha']

    def review_current(request):
        assert request.physical_session_id is None and request.generation_workspace_only
        def field(name):
            return json.JSONDecoder().raw_decode(request.prompt.split(f'"{name}": ', 1)[1])[0]
        candidate, basis = field('sealed_candidate'), field('review_basis')
        assert candidate['bundle_sha'] == basis['bundle_sha']
        entry, = candidate['files']
        assert entry['target_uri'] == 'workspace://project/weekly.txt'
        finding = f"weekly.txt contains {entry['text']}"
        verdict = {'verdict': 'pass'} if entry['text'] == 'week_start=Saturday' else {'verdict': 'rework', 'return_to': 'build'}
        return {'outcome': 'completed', 'summary': 'Reviewed sealed file', 'review': dict(basis, finding=finding, **verdict)}

    a = await build('Monday')
    first_review = await assign('review')
    basis_a = first_review['input']['pilot_review_basis']
    await submit(first_review, review_current)
    report = (await sim.task(tid))['documents']['review_report']
    assert (report['bundle_sha'], report['verdict']) == (a, 'rework')
    b = await build('Saturday', 'weekly.txt contains week_start=Monday')
    assert a != b
    second_review = await assign('review')
    basis_b = second_review['input']['pilot_review_basis']
    assert basis_b['bundle_sha'] == b and basis_b['validation_sha'] != basis_a['validation_sha']
    await submit(second_review, {'outcome': 'completed', 'summary': 'Stale approval',
                                 'review': dict(basis_a, finding='Approval citing A', verdict='pass')})
    async with kernel.db.tx() as c:
        saved = await one(c, 'SELECT status,error FROM core.runs WHERE run_id=%s', (second_review['run_id'],))
        accepted = await one(c, 'SELECT accepted_run FROM core.pilot_role_work WHERE project_id=%s AND role_id=%s AND work_id=%s',
                             ('p1', 'review', str(tid)))
    assert saved['status'] == 'failed' and saved['error']['type'] == 'invalid_stage_receipt'
    assert 'bundle_sha' in saved['error']['message']
    assert accepted['accepted_run'] == first_review['run_id']
    retry = await kernel.claim('stage-worker', pilot_worker=True)
    assert kernel.pilot_assignment(retry) == ('review', str(tid)) and retry['input']['pilot_review_basis'] == basis_b
    await submit(retry, review_current)
    report = (await sim.task(tid))['documents']['review_report']
    assert (report['bundle_sha'], report['verdict']) == (b, 'pass')


@pytest.mark.parametrize('accepted_before_loss', [False, True], ids=['before-acceptance', 'after-acceptance'])
async def test_stage_session_recovery_at_acceptance_boundary(
        kernel, sim, fake_harness, formal_stage_context, monkeypatch, accepted_before_loss):
    from assistant_kernel.core.db import one
    from assistant_kernel.core.kernel import LeaseLost

    ctx = formal_stage_context
    tid = (await kernel.receive('p1', role='pm', text='Prepare weekly reporting requirements'))['task_id']

    async def assign(role, instruction):
        sim.script('supervisor:evaluate', next_step(role, instruction))
        await sim.step()
        await kernel.act('p1', (await sim.item('p1'))['item_id'], 'execute')
        run = await kernel.claim('stage-worker', pilot_worker=True)
        assert kernel.pilot_assignment(run) == (role, str(tid))
        return run

    async def accepted_requirements():
        async with kernel.db.tx() as c:
            return await one(c, '''SELECT accepted_run, receipt FROM core.pilot_role_work
                WHERE project_id=%s AND role_id='requirements' AND work_id=%s''', ('p1', str(tid)))

    first = await assign('requirements', 'Specify reporting weeks')
    old_body = 'Accounting calendar version Q17'
    correction = 'Use the revised calendar version R24'
    fake_harness.script('supervisor', {'outcome': 'completed', 'summary': 'Requirements ready', 'markdown': old_body})
    result = await job.execute_pilot_turn(first, ctx)
    lost = result['session_id']
    probes = []

    def session_available(project, session):
        probes.append((project, session))
        return session != lost

    if not accepted_before_loss:
        monkeypatch.setattr(fake_harness, 'session_available', session_available, raising=False)
        await kernel.receive('p1', role='pm', text=correction)
    await kernel.complete(first, result)
    if accepted_before_loss:
        monkeypatch.setattr(fake_harness, 'session_available', session_available, raising=False)
    # A sender missing the acknowledgement may redeliver the exact same result.
    with pytest.raises(LeaseLost):
        await kernel.complete(first, result)

    before = await accepted_requirements()
    documents = (await sim.task(tid))['documents']
    if accepted_before_loss:
        assert before['accepted_run'] == first['run_id'] and before['receipt']['markdown'] == old_body
        version = documents['task_contract']['sha256']
        role, instruction = 'design', 'Design from the accepted requirements'
    else:
        assert before is None and 'task_contract' not in documents
        role, instruction = 'requirements', 'Update the requirements using the pending correction'

    resumed = await assign(role, instruction)
    assert resumed['pilot_binding']['native_id'] == lost
    fake_harness.script('supervisor', {'outcome': 'completed', 'summary': 'Updated work',
                                       'markdown': 'Design complete' if accepted_before_loss else correction})
    recovered = await job.execute_pilot_turn(resumed, ctx)
    call = fake_harness.calls[-1]
    assert probes == [('p1', lost)]
    assert call.physical_session_id is None and recovered['session_id'] != lost
    assert call.cwd.name == role and str(tid) in call.prompt and instruction in call.prompt
    if accepted_before_loss:
        assert version in call.prompt and old_body in call.prompt
    else:
        assert correction in call.prompt and old_body not in call.prompt
    await kernel.complete(resumed, recovered)
    await sim.assert_consistent()
    accepted = await accepted_requirements()
    final = (await sim.task(tid))['documents']
    if accepted_before_loss:
        assert accepted == before and final['task_contract'] == documents['task_contract']
        assert final['solution_design']['role_id'] == 'design'
    else:
        assert accepted['accepted_run'] == resumed['run_id'] and accepted['receipt']['markdown'] == correction
        assert final['task_contract']['role_id'] == 'requirements'
    async with kernel.db.tx() as c:
        binding = await one(c, 'SELECT native_id,holder,paused FROM core.pilot_threads WHERE project_id=%s', ('p1',))
        runs = await one(c, '''SELECT count(*) AS n FROM core.runs WHERE task_id=%s AND run_type='pm_turn'
            AND input->>'stage'='requirements' ''', (tid,))
    assert binding == {'native_id': recovered['session_id'], 'holder': None, 'paused': False}
    assert runs['n'] == (1 if accepted_before_loss else 2)


async def test_formal_stage_brief_pins_correction_and_rejects_late_input(kernel, sim, fake_harness, tmp_path, monkeypatch):
    from assistant_kernel.core.db import one

    sha = 'c' * 64
    async with kernel.db.tx() as c:
        await c.execute('''INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,stage_roles)
            VALUES ('p1','shared','weekly',true,true)''')
        await c.execute('INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES (\'p1\',\'requirements\',%s)', (sha,))

    def config(settings, project, role):
        return SimpleNamespace(agent_id=role, config_sha256=sha, role_text=role, skills_text='', model='test',
            provider='openai', timeout_seconds=60, reasoning_effort=None, model_context_window_tokens=None,
            model_auto_compact_token_limit=None, selected_skill_paths=(), disabled_skill_paths=())

    monkeypatch.setattr(job, 'load_product_agent', config)
    ctx = ExecutionContext(kernel, {'settings': kernel.settings, 'pilot_public_root': tmp_path / 'public',
                                    'pilot_harness': fake_harness})
    (tmp_path / 'public' / 'requirements').mkdir(parents=True)
    task_id = (await kernel.receive('p1', role='pm', text='Prepare weekly report', user_id='owner'))['task_id']
    sim.script('supervisor:evaluate', next_step('requirements', 'Prepare the requirements'))
    await sim.step()
    card = await sim.item('p1')
    await kernel.act('p1', card['item_id'], 'execute')
    correction = 'Correction before claim: use fiscal weeks and include A11.'
    from assistant_kernel.core.images import image_path
    from .test_image_input import stored
    screenshot = stored(kernel.settings)
    await kernel.receive('p1', role='pm', text=correction, user_id='owner', images=[screenshot])

    run = await kernel.claim('stage-worker', pilot_worker=True)
    work = {'outcome': 'completed', 'summary': 'Requirements complete', 'markdown': 'Fiscal-week requirements'}
    fake_harness.script('supervisor', work)
    result = await job.execute_pilot_turn(run, ctx)
    assert correction in fake_harness.calls[-1].prompt
    assert tuple(fake_harness.calls[-1].image_paths) == (image_path(kernel.settings, 'p1', screenshot),)

    late = 'Correction during execution: also include A12.'
    await kernel.receive('p1', role='pm', text=late, user_id='owner')
    await kernel.complete(run, result)

    task = await sim.task(task_id)
    async with kernel.db.tx() as c:
        saved = await one(c, 'SELECT status FROM core.runs WHERE run_id=%s', (run['run_id'],))
        accepted = await one(c, 'SELECT accepted_run FROM core.pilot_role_work WHERE accepted_run=%s', (run['run_id'],))
        late_row = await one(c, 'SELECT consumed_by_run_id FROM core.messages WHERE body->>\'text\'=%s', (late,))
    assert saved == {'status': 'succeeded'}
    assert accepted is None
    assert task['state'] == 'supervising'
    assert late_row['consumed_by_run_id'] is None


async def test_invalid_stage_receipt_returns_to_same_role(kernel, sim, tmp_path):
    from assistant_kernel.core.db import one

    role, sha = 'requirements', 'd' * 64
    async with kernel.db.tx() as c:
        await c.execute('''INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,stage_roles)
            VALUES ('p1','shared','weekly',true,true)''')
        await c.execute('INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES (%s,%s,%s)', ('p1', role, sha))
    (tmp_path / 'public' / role).mkdir(parents=True)
    task_id = (await kernel.receive('p1', role='pm', text='Prepare weekly report'))['task_id']
    sim.script('supervisor:evaluate', next_step(role, 'Prepare the requirements'))
    await sim.step()
    await kernel.act('p1', (await sim.item('p1'))['item_id'], 'execute')
    run = await kernel.claim('stage-worker', pilot_worker=True)
    work = {'outcome': 'completed', 'summary': 'Missing document body'}
    result = {'outcome': 'completed', 'summary': work['summary'],
              'pilot_receipt': {'work': work, 'native_id': 'repair-session', 'config_sha256': sha,
                                'generation': run['pilot_binding']['generation']}}
    await kernel.complete(run, result)

    async with kernel.db.tx() as c:
        saved = await one(c, 'SELECT status,error FROM core.runs WHERE run_id=%s', (run['run_id'],))
        queued = await one(c, """SELECT input FROM core.runs WHERE task_id=%s AND status='queued' ORDER BY created_at DESC LIMIT 1""", (task_id,))
        binding = await one(c, 'SELECT holder,paused FROM core.pilot_threads WHERE project_id=%s', ('p1',))
    assert saved['status'] == 'failed'
    assert saved['error']['type'] == 'invalid_stage_receipt'
    assert 'markdown' in saved['error']['message']
    assert queued['input']['stage'] == 'requirements'
    assert queued['input']['stage_assignment']['role_id'] == role
    assert queued['input']['stage_receipt_error']['role'] == role
    assert binding == {'holder': None, 'paused': False}

    retry = await kernel.claim('stage-worker', pilot_worker=True)
    valid = {'outcome': 'completed', 'summary': 'Requirements repaired', 'markdown': 'Complete requirements'}
    await kernel.complete(retry, {'outcome': 'completed', 'summary': valid['summary'],
                                  'pilot_receipt': {'work': valid, 'native_id': 'repair-session',
                                                    'config_sha256': sha,
                                                    'generation': retry['pilot_binding']['generation']}})
    async with kernel.db.tx() as c:
        final = await one(c, 'SELECT status FROM core.runs WHERE run_id=%s', (retry['run_id'],))
        accepted = await one(c, 'SELECT accepted_run FROM core.pilot_role_work WHERE project_id=%s AND role_id=%s AND work_id=%s',
                             ('p1', role, str(task_id)))
    assert final == {'status': 'succeeded'}
    assert accepted['accepted_run'] == retry['run_id']


@pytest.mark.parametrize('changed_role', [False, True], ids=['accept-original', 'reject-stale'])
async def test_claimed_stage_receipt_during_drain(kernel, sim, changed_role):
    from assistant_kernel.core import team_mode
    from assistant_kernel.core.db import one
    from assistant_kernel.core.kernel import LeaseLost

    project, role, sha = 'p1', 'requirements', 'b' * 64
    async with kernel.db.tx() as c:
        await c.execute('''INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,stage_roles)
            VALUES (%s,'shared','weekly',true,true)''', (project,))
        await c.execute('INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES (%s,%s,%s)',
                        (project, role, sha))
    tid = (await kernel.receive(project, role='pm', text='Prepare weekly report'))['task_id']
    sim.script('supervisor:evaluate', next_step(role))
    await sim.step()
    await kernel.act(project, (await sim.item(project))['item_id'], 'execute')
    run = await kernel.claim('stage-worker', pilot_worker=True, team_project=project)
    assert run['input']['stage_assignment']['role_id'] == role
    await team_mode.switch(kernel, project, 'draining')
    task = await sim.task(tid)
    async with kernel.db.tx() as c:
        assert await stage_roles.assignment(c, task, role) is None
        if changed_role:
            await c.execute('UPDATE core.pilot_roles SET config_sha256=%s WHERE project_id=%s AND role_id=%s',
                            ('c' * 64, project, role))
    work = {'outcome': 'completed', 'summary': 'Requirements complete', 'markdown': 'Weekly report scope'}
    result = {**work, 'pilot_receipt': {'work': work, 'native_id': 'weekly-session', 'config_sha256': sha,
                                       'generation': run['pilot_binding']['generation']}}
    await kernel.complete(run, result)
    async with kernel.db.tx() as c:
        saved = await one(c, 'SELECT status,error FROM core.runs WHERE run_id=%s', (run['run_id'],))
        accepted = await one(c, 'SELECT accepted_run FROM core.pilot_role_work WHERE project_id=%s AND role_id=%s AND work_id=%s',
                             (project, role, str(tid)))
        binding = await one(c, 'SELECT paused,holder FROM core.pilot_threads WHERE project_id=%s', (project,))
    if changed_role:
        assert saved['status'] == 'failed' and saved['error']['type'] == 'pilot_role_changed'
        assert accepted is None and 'task_contract' not in (await sim.task(tid))['documents']
    else:
        assert saved['status'] == 'succeeded', saved
        assert accepted['accepted_run'] == run['run_id']
        assert (await sim.task(tid))['documents']['task_contract']['role_id'] == role
        assert binding == {'paused': False, 'holder': None}
        with pytest.raises(LeaseLost):
            await kernel.complete(run, result)
