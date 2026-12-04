"""Batch-two regression cases using the real Kernel and disposable state."""
import uuid

import pytest
from psycopg.types.json import Jsonb
from assistant_kernel.core import gitdelivery, operations
from assistant_kernel.core.executors.delivery import reconcile_publication


async def test_expired_publisher_cannot_record_a_new_intent(kernel):
    from assistant_kernel.core.kernel import LeaseLost

    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.runs(project_id,run_type) VALUES ('p1','publish')")
    run = await kernel.claim("publisher", run_types=("publish",))
    assert run is not None
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.runs SET lease_until=now()-interval '1 second' WHERE run_id=%s",
                        (run["run_id"],))
    with pytest.raises(LeaseLost):
        await kernel.pin_git_release(run, {})


async def test_readonly_consult_returns_to_origin_without_replacing_report(kernel, sim):
    sha = 'a' * 64
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,native_id) VALUES ('p1','public','weekly',true,'thread')")
        await c.execute("INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES ('p1','analyst',%s)", (sha,))
        rid = uuid.uuid4()
        await c.execute("INSERT INTO core.runs(project_id,run_id,run_type,status,result) VALUES ('p1',%s,'job','succeeded',%s)", (rid, Jsonb({'pilot_receipt': {'generation': 1, 'config_sha256': sha}})))
        await c.execute("INSERT INTO core.pilot_role_work VALUES ('p1','analyst','weekly',%s,%s)", (rid,Jsonb({'summary':'V3'})))
    await kernel.receive('p1', role='supervisor', text='private question', chat_id='original', user_id='reader')
    supervisor = await kernel.claim('control')
    selection = dict((await kernel.consultable_work('p1'))[0], accepted_run=str(rid))
    await kernel.complete(supervisor, {'consult_work': selection})
    run = await kernel.claim('isolated', pilot_worker=True)
    assert run['run_type'] == 'role_turn' and run['task_id'] is None
    assert 'private question' not in str(run['input'])
    work = {'outcome':'completed','summary':'V3 A04 A11'}
    await kernel.complete(run, {**work,'pilot_receipt':{'native_id':'thread','generation':1,'config_sha256':sha,'work':work}})
    follow = await kernel.claim('control')
    assert follow['input']['consulted_role']['report'] == 'V3 A04 A11'
    await kernel.complete(follow, {'reply':'V3 A04 A11'})
    delivered, = [m for m in await sim.outbound('p1') if m['body'].get('text') == 'V3 A04 A11']
    assert (delivered['chat_id'], delivered['user_id']) == ('original','reader')
    assert (await kernel.consultable_work('p1'))[0]['accepted_run'] == rid


def test_git_recovery_keeps_exact_range_after_later_commit(tmp_path, monkeypatch):
    repo = tmp_path/'repo'
    gitdelivery.init_repository(repo)
    cfg = {'repo':repo,'main':'main'}
    old = gitdelivery.git('rev-parse','HEAD',cwd=repo)
    (repo/'report.txt').write_text('V3',encoding='utf-8')
    candidate = gitdelivery.commit_all(repo,'report')
    (repo/'later.txt').write_text('later',encoding='utf-8')
    head = gitdelivery.commit_all(repo,'later')
    bundle = 'git:'+candidate
    task = {'project_id':'p','task_id':'t','kind':'delivery','execution_mode':'operation','source_message_id':'m','documents':{'task_contract':{'sha256':'brief','operation_scope':{'targets':['report.txt'],'effect':'maintained_files'}}},'approvals':{'release':{'bundle_sha':bundle,'review_sha':None}}}
    authority = operations.authority(task)
    task['documents'].update(operation_authority=authority, implementation_report={'bundle_sha':bundle}, validation={'passed':True,'bundle_sha':bundle,'operation_authority':authority})
    intent = {'project_id':'p','task_id':'t','run_id':'r','repo':str(repo.resolve()),'main':'main','base':old,'bundle_sha':bundle,'files':['report.txt'],'approval':task['approvals']['release']}
    run = {'run_id':'r','input':{'bundle_sha':bundle,'git_intent': intent}}
    monkeypatch.setattr(gitdelivery,'config',lambda *a:cfg)
    assert reconcile_publication(None,task,run)['files'] == ['git://main/report.txt']
    assert gitdelivery.git('rev-parse','main',cwd=repo) == head
    intent['files'].append('later.txt')
    with pytest.raises(ValueError):
        reconcile_publication(None,task,run)


@pytest.mark.parametrize('reason', ['deliver', 'correction', 'blocked'])
async def test_card_delegated_report_preserves_correction(kernel, sim, reason, fake_harness, project_files, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from assistant_kernel.core.dispatch import ExecutionContext
    from assistant_kernel.core.executors import job
    from assistant_kernel.core.executors.pm import execute_pm
    from .test_operations import start_operation
    from .sim import pm, report, next_step
    from assistant_kernel.core.db import one

    task = await start_operation(kernel, 'Update weekly report', channel='discord',
                                 chat_id='weekly-thread', user_id='weekly-reader')
    scope = {'effect': 'maintained_files', 'targets': ['weekly.txt'], 'verification': 'V3 with A04 and A11'}
    sim.script('pm_turn', pm('completed', report=report('task_contract', 'brief-v3', operation_scope=scope)))
    await sim.step()
    sha = 'a' * 64
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background,role_delivery,native_id) VALUES ('p1','public','weekly',true,'thread')")
        await c.execute("INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES ('p1','analyst',%s)", (sha,))
    sim.script('supervisor:evaluate', dict(next_step('build'), execution_role='analyst'))
    await sim.step()
    item = await sim.item('p1')
    assert item['content']['role_assignment']['role_id'] == 'analyst'
    assert 'execution note' in item['content']['message']
    note = 'Change the title only'
    await kernel.act('p1', item['item_id'], 'execute', {'text': note})
    run = await kernel.claim('worker', pilot_worker=True)
    assert kernel.pilot_assignment(run) == ('analyst', str(task['task_id']))
    if reason == 'correction':
        kernel.triage = False
        await kernel.receive('p1', role='pm', text='Correct the threshold for A11')
    result = {'outcome':'completed','summary':'Weekly V3','changes':[
        {'path':'weekly.txt','expected_sha256':None,'content':'Weekly V3 A04 A11'}]}
    if reason == 'blocked':
        result = {'outcome': 'needs_pm', 'question': 'Which fiscal week?', 'progress': 'Totals checked'}
    monkeypatch.setattr(job, 'load_product_agent', lambda *args: SimpleNamespace(agent_id='analyst',
        config_sha256=sha, role_text='Analyst', skills_text='', model='test', provider='openai',
        timeout_seconds=60, reasoning_effort=None, model_context_window_tokens=None,
        model_auto_compact_token_limit=None, selected_skill_paths=(), disabled_skill_paths=()))
    (tmp_path/'public'/'analyst').mkdir(parents=True)
    ctx = ExecutionContext(kernel, {'settings': kernel.settings, 'pilot_public_root': tmp_path/'public',
                                    'pilot_harness': fake_harness, 'harness': fake_harness})
    fake_harness.script('supervisor', result)
    await kernel.complete(run, await job.execute_pilot_turn(run, ctx))
    assert note in fake_harness.calls[-1].prompt
    current = await kernel.get_task(task['task_id'])
    async with kernel.db.tx() as c:
        recorded = await one(c,'SELECT status,result,error FROM core.runs WHERE run_id=%s', (run['run_id'],))
        accepted = await one(c,'SELECT accepted_run FROM core.pilot_role_work WHERE project_id=%s AND role_id=%s', ('p1','analyst'))
    assert recorded['status'] == 'succeeded', recorded['error']
    if reason != 'deliver':
        assert current['stage'] == 'operate' and current['state'] == 'pm'
        assert accepted is None and 'implementation_report' not in current['documents']
        follow = await kernel.claim('pm', run_types=('pm_turn',))
        assert follow['input']['candidate_run'] == str(run['run_id'])
        fake_harness.script('pm', {'outcome': 'needs_input', 'summary': 'Reviewing',
                                   'questions': [{'id': 'week', 'text': 'Which week?'}]})
        await execute_pm(follow, ctx)
        prompt = fake_harness.calls[-1].prompt
        if reason == 'blocked':
            assert 'Which fiscal week?' in prompt and 'Totals checked' in prompt
        else:
            assert 'Weekly V3 A04 A11' in prompt and 'Correct the threshold for A11' in prompt
    else:
        assert current['state'] == 'validating'
        assert accepted['accepted_run'] == run['run_id']
        doc = current['documents']['implementation_report']
        assert doc['role_id'] == 'analyst' and doc['bundle_sha'] == recorded['result']['report']['bundle_sha']
        from assistant_kernel.core.dispatch import ExecutionContext
        from assistant_kernel.core.executors.delivery import execute_publish, execute_validation
        from assistant_kernel.core.gateway.config import GatewayConfig, ProjectChannels
        from assistant_kernel.core.gateway.service import GatewayService
        from .test_gateway import FakeTransport

        ctx = ExecutionContext(kernel, {'settings': kernel.settings})
        validation = await kernel.claim('validator', run_types=('validation',))
        checked = await execute_validation(validation, ctx)
        assert checked['passed'], checked
        await kernel.complete(validation, checked)
        sim.script('supervisor:evaluate', next_step('release'))
        await sim.step()
        release = await sim.item('p1')
        assert release['content']['decision'] == 'release'
        await kernel.act('p1', release['item_id'], 'approve')
        publisher = await kernel.claim('publisher', run_types=('publish',))
        assert publisher['input']['bundle_sha'] == doc['bundle_sha']
        published = await execute_publish(publisher, ctx)
        assert published['outcome'] == 'published', published
        await kernel.complete(publisher, published)
        vault = kernel.settings.data_root / 'vaults' / 'p1'
        assert (vault / 'weekly.txt').read_text('utf-8') == 'Weekly V3 A04 A11'
        assert (await sim.task(task['task_id']))['state'] == 'completed'
        receipt, = [m for m in await sim.outbound('p1') if m['task_id'] == task['task_id']
                    and 'weekly.txt' in m['body']['text'] and 'Update weekly report' in m['body']['text']]
        assert (receipt['channel'], receipt['chat_id'], receipt['user_id']) == ('discord', 'weekly-thread', 'weekly-reader')
        transport = FakeTransport()
        gateway = GatewayService(kernel, GatewayConfig(guild_id='g', allowed_user_ids=frozenset({'weekly-reader'}),
                                 projects={'p1': ProjectChannels('p1', 'default-pm', 'supervisor')}), transport)
        await gateway.deliver_outbox()
        sent = [m for m in transport.messages.values() if m['text'] == receipt['body']['text']]
        assert [m['channel'] for m in sent] == ['weekly-thread']
        assert (await kernel.get_message(receipt['message_id']))['delivery_status'] == 'sent'
    await sim.assert_consistent()
