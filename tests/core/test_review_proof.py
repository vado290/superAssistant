
# Project-agnostic scoped review: fictional documents and role assignments only.
import hashlib
import json
from .test_design_checks import ask, design_ready, reply_for, staff_call, submit, stage
from .test_stage_roles import formal_stage_context  # noqa: F401
from .sim import next_step
import pytest
from assistant_kernel.core import cards, design_checks as dc
from assistant_kernel.core.db import one
from assistant_kernel.core.executors.job import execute_pilot_turn
from assistant_kernel.core.gateway.render import render_item


async def grant_for(kernel,tid,ids=("invoice.valid","dedup-4")):
    task=await kernel.get_task(tid)
    async with kernel.db.tx() as c:
        role=await one(c,"SELECT config_sha256 FROM core.pilot_roles WHERE project_id='p1' AND role_id='review'")
    grant=dict(project_id="p1",task_id=str(tid),role='review',basis=dc.current(task),
               access="two_revisions_read_only",approval_ref="fixture-confirmed",checks=ids,
               reviewer_config=role["config_sha256"])
    p=kernel.settings.data_root/'config'/'review-scopes'/f'{tid}.json'
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(json.dumps(grant))
    return p


def demo_probe(folder,expected):
    assert {p.name for p in folder.iterdir()}==set(expected)=={"task_contract.md","solution_design.md"}
    assert {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}==expected
    return dict(read_only=True,version="fixture",sha256=expected)


def response(run):
    msg=reply_for(run)
    msg['feasibility']=dict(verdict='pass',items=[dict(id=i,verdict='pass',environment='fixture',
        evidence='input and expected row',counterexample='duplicate receipt',pass_if='one row',
        fail_if='two rows',action='archive result') for i in run['input']['design_check']['scope']['checks']])
    return msg


@pytest.mark.parametrize('ids',[('invoice.valid','dedup-4'),tuple('case_%02d'%n for n in range(11)),('only',),('收件.甲','voice-9')])
async def test_scoped_e2e(kernel,sim,formal_stage_context,fake_harness,ids):
    ctx=formal_stage_context
    tid=await design_ready(ctx,sim)
    await grant_for(kernel,tid,ids)
    fake_harness.preflight_review=demo_probe
    request=ask()
    del request["ask_staff"]["approved_excerpts"]
    sim.script("supervisor:evaluate",request)
    await sim.step()
    run=await kernel.claim('review-worker',pilot_worker=True)
    assert dc.isolated(run)
    await submit(ctx,run,response(run))
    task=await kernel.get_task(tid)
    record=task["documents"]["design_check"]
    assert record["state"]=='pass' and not dc.gates_build(task)
    assert record['design_verdict']['ref']!=record['feasibility']['ref']
    assert len(record['feasibility']['items'])==len(ids)
    async with kernel.db.tx() as conn:
        history = await dc.handoff_index(conn, "p1", tid)
        assert not await dc.handoff_index(conn, "p2", tid)
    proof = history[-1]["registered_review"]
    assert proof["items"] == {key: "pass" for key in ids}
    assert proof["design_ref"] == record["design_verdict"]["ref"]
    assert proof["feasibility_ref"] == record["feasibility"]["ref"]
    assert "finding" not in proof and "evidence" not in proof and "native_id" not in str(history)
    assert "review_report" not in task['documents']
    assert 'design' not in task['approvals']
    call=fake_harness.calls[-1]
    assert not call.cwd.exists() and call.physical_session_id is None
    assert call.generation_workspace_only and not call.scoped_tools and call.sandbox=='read-only'
    assert "SAMPLE PRIVATE DRAFT" not in call.prompt and "author_runs" in call.prompt
    assert 'Review only the supplied approved excerpts' not in call.prompt
    sim.script('supervisor:evaluate',next_step('build','prepare files'))
    await sim.step()
    card=await sim.item('p1')
    assert card['content']['approve']==['design']
    await kernel.act("p1",card["item_id"],"execute")
    assert (await kernel.claim("builder",pilot_worker=True))['input']['stage']=='build'
    await sim.assert_consistent()


@pytest.mark.parametrize('case',['missing','duplicate','partial','wrongverdict','incomplete','revoked','changed','failed','rework','newid'])
async def test_no_partial_pass(kernel,sim,formal_stage_context,fake_harness,case):
    ctx=formal_stage_context
    tid=await design_ready(ctx,sim)
    scope=await grant_for(kernel,tid)
    fake_harness.preflight_review=demo_probe
    run=await staff_call(kernel,sim)
    msg=response(run)
    f=msg['feasibility']
    items=f['items']
    if case=='missing': del msg['feasibility']
    if case=='duplicate': items[-1]=items[0]
    if case=='partial': items.pop()
    if case=='wrongverdict': items[-1]['verdict']='blocked'
    if case=='incomplete': items[0]['evidence']=''
    if case=='newid': items[0]['id']='something_else'
    if case=='failed': items[-1]['verdict']=f['verdict']='blocked'
    if case=='rework': items[-1]['verdict']=f['verdict']='rework'
    fake_harness.script('supervisor',msg)
    out=await execute_pilot_turn(run,ctx)
    if case=='revoked': scope.unlink()
    if case=='changed': out['review_preflight']['sha256']={}
    await kernel.complete(run,out)
    task=await kernel.get_task(tid)
    assert dc.gates_build(task)
    assert task['documents']['design_check']['state']==('rework' if case=='rework' else 'blocked')
    assert 'design' not in task['approvals']
    await sim.assert_consistent()


@pytest.mark.parametrize("case",['role','project_id','checks','task_id','basis','access','reviewer_config','approval_ref'])
async def test_no_authority_by_prompt(kernel,sim,formal_stage_context,case):
    tid=await design_ready(formal_stage_context,sim)
    p=await grant_for(kernel,tid)
    data=json.loads(p.read_text())
    data[case]='wrong' if case!='approval_ref' else ''
    p.write_text(json.dumps(data))
    sim.script('supervisor:evaluate',ask())
    await sim.step()
    assert cards.internal_wait(await sim.item("p1"))
    assert await kernel.claim("none",pilot_worker=True) is None


@pytest.mark.parametrize('case',['removed','bad_hash','cannot_launch','no_runtime'])
async def test_unavailable_runtime_does_not_pause_team(kernel,sim,formal_stage_context,fake_harness,case):
    tid=await design_ready(formal_stage_context,sim)
    p=await grant_for(kernel,tid)
    run=await staff_call(kernel,sim)
    calls=len(fake_harness.calls)
    if case=='removed': p.unlink()
    if case=='bad_hash': fake_harness.preflight_review=lambda folder,expected: {}
    if case=='cannot_launch':
        def bad(*args): raise ValueError('sandbox: launch failed')
        fake_harness.preflight_review=bad
    out=await execute_pilot_turn(run,formal_stage_context)
    assert 'review_not_started' in out
    await kernel.complete(run,out)
    assert len(fake_harness.calls)==calls
    task=await kernel.get_task(tid)
    record=task['documents']['design_check']
    assert record['state']=='blocked' and record['phase']=='preflight'
    assert not record.get('independent')
    async with kernel.db.tx() as c:
        team=await one(c,"select native_id,paused,holder from core.pilot_threads where project_id='p1'")
        assert not team['paused'] and not team['holder'] and team['native_id']==run['pilot_binding']['native_id']
    await sim.assert_consistent()


async def test_ledger_retains_prior_revisions(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    run=await stage(kernel,sim,'design')
    await submit(formal_stage_context,run,dict(outcome='completed',summary='revised',markdown='sensitive draft not to share'))
    async with kernel.db.tx() as c:
        history=await dc.handoff_index(c,'p1',tid)
        assert not await dc.handoff_index(c,'p2',tid)
    assert [i['actor'] for i in history]==['requirements','design','design']
    assert history[1]['submitted']!=history[2]['submitted']
    assert all(i['config_match'] and i['body_match'] for i in history)
    context=dc.handoff_context(history)
    assert 'sensitive draft' not in context and 'SAMPLE PRIVATE' not in context and 'native_id' not in context


async def test_internal_wait_has_separate_deadline_and_dedup(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    wait=dict(decision='wait_for_receipt',receipt_kind='internal',condition='runtime proof pending')
    sim.script("supervisor:evaluate",wait)
    await sim.step()
    item=await sim.item('p1')
    assert cards.internal_wait(item)
    assert 'internal handoff' in str(render_item(item))
    assert not await kernel.expire_idle_tasks(days=0)
    assert not await kernel.expire_idle_tasks(days=0)
    async with kernel.db.tx() as c:
        count=await one(c,"select count(*) n from core.task_events where kind='internal_wait_due' and task_id=%s",(tid,))
        assert count['n']==1
    await kernel.act("p1",item["item_id"],"revise",{"text":"receipt r1"})
    sim.script("supervisor:evaluate",wait)
    await sim.step()
    item=await sim.item('p1')
    with pytest.raises(ValueError):
        await kernel.act("p1",item["item_id"],"revise",{"text":"receipt   r1"})
    assert (await sim.item('p1'))['item_id']==item['item_id']
    await kernel.act("p1",item["item_id"],"revise",{"text":"receipt r2"})
    await sim.assert_consistent()


async def test_grant_cannot_be_bypassed_by_direct_move(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    await grant_for(kernel,tid)
    sim.script('supervisor:evaluate',next_step('build','unsafe shortcut'))
    await sim.step()
    assert cards.internal_wait(await sim.item('p1'))
    assert 'design' not in (await kernel.get_task(tid))['approvals']


async def test_revoke_between_proposal_and_click(kernel,sim,formal_stage_context,fake_harness):
    tid=await design_ready(formal_stage_context,sim)
    p=await grant_for(kernel,tid)
    fake_harness.preflight_review=demo_probe
    run=await staff_call(kernel,sim)
    await submit(formal_stage_context,run,response(run))
    sim.script('supervisor:evaluate',next_step('build','hold'))
    await sim.step()
    item=await sim.item('p1')
    assert item['kind']=='next_step'
    p.unlink()
    with pytest.raises(cards.StaleItem):
        await kernel.act("p1",item["item_id"],"execute")
    assert 'design' not in (await kernel.get_task(tid))['approvals']
    await sim.assert_consistent()


async def test_preflight_then_recovery_once(kernel,sim,formal_stage_context,fake_harness):
    tid=await design_ready(formal_stage_context,sim)
    await grant_for(kernel,tid)
    first=await staff_call(kernel,sim)
    await kernel.complete(first,await execute_pilot_turn(first,formal_stage_context))
    sim.script('supervisor:evaluate',dict(decision='wait_for_receipt',receipt_kind='internal',condition='sandbox'))
    await sim.step()
    item=await sim.item('p1')
    assert cards.internal_wait(item)
    await kernel.act('p1',item['item_id'],'revise',{'text':'preflight recovered: check-2'})
    with pytest.raises(cards.StaleItem):
        await kernel.act('p1',item['item_id'],'revise',{'text':'preflight recovered: check-2'})
    fake_harness.preflight_review=demo_probe
    second=await staff_call(kernel,sim,'check-2')
    await submit(formal_stage_context,second,response(second))
    assert not dc.gates_build(await kernel.get_task(tid))
    await sim.assert_consistent()


@pytest.mark.parametrize('case', ['empty', 'implicit_target', 'unrelated_quote', 'unused_quote', 'owner_edit', 'new_input', 'late_input',
                                  'mixed', 'design_rework', 'draft', 'external', 'choice', 'revoked'])
async def test_blocked_design_return_boundary(kernel, sim, formal_stage_context, fake_harness, case):
    ctx = formal_stage_context
    tid = await design_ready(ctx, sim)
    grant = await grant_for(kernel, tid)
    fake_harness.preflight_review = demo_probe
    # A revision that requested review is not, just because it exists, an author assignment.
    note = 'Review the current material. PRIVATE_FIXTURE'
    edit = 'Change the existing table heading to Settlement date.'
    if case in ('owner_edit', 'unused_quote'):
        note += ' Also: ' + edit
    sim.script('supervisor:evaluate', dict(decision='wait_for_receipt', receipt_kind='internal', condition='fixture'))
    await sim.step()
    old = await sim.item('p1', tid)
    await kernel.act('p1', old['item_id'], 'revise', {'text': note})
    review = await staff_call(kernel, sim)
    outcome = response(review)
    outcome['design_review']['verdict'] = 'rework' if case == 'design_rework' else 'blocked'
    outcome['feasibility']['verdict'] = 'blocked'
    for row in outcome['feasibility']['items']:
        row['verdict'] = 'blocked'
    if case == 'mixed':
        outcome['feasibility']['items'][-1]['verdict'] = 'rework'
    if case == 'new_input':
        await kernel.receive('p1', role='pm', text=edit)
    await submit(ctx, review, outcome)
    if case == 'draft':
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.tasks SET documents=documents || %s::jsonb WHERE task_id=%s",
                            (json.dumps({'stage_draft': {'role': 'design'}}), tid))
    elif case == 'revoked':
        grant.unlink()  # only the fixture grant in tmp_path
    elif case == 'late_input':
        thinking = await kernel.claim('thinking', run_types=('supervisor',))
        assert (await kernel.receive('p1', role='pm', text=edit))['task_id'] == tid
        await kernel.complete(thinking, next_step('design', 'Continue unchanged'))
        assert await sim.item('p1', tid) is None  # re-evaluate; never park from an obsolete result
    # An ordinary, nonempty instruction can still be empty work; no language-specific classifier.
    concrete = case in ('owner_edit', 'new_input', 'late_input', 'mixed', 'design_rework', 'draft', 'revoked')
    decision = next_step('design', 'Edit the table as requested: ' + edit if concrete else 'Coordinate again and come back when ready.')
    if case == 'implicit_target':
        decision.pop('target_stage')
    if case in ('owner_edit', 'unrelated_quote', 'unused_quote'):
        decision['revision_edit'] = edit
    if case == 'external':
        decision = dict(decision='wait_for_receipt', receipt_kind='external', condition='Await vendor response')
    if case == 'choice':
        decision = dict(decision='ask_user', questions=[dict(id='scope', text='Defer this item?')])
    sim.script('supervisor:evaluate', decision)
    await sim.step()
    card = await sim.item('p1', tid)
    parked = case in ('empty', 'implicit_target', 'unrelated_quote', 'unused_quote')
    assert cards.internal_wait(card) == parked
    assert 'PRIVATE_FIXTURE' not in str(card) and 'revision_edit' not in card['content']
    assert not (await kernel.get_task(tid))['approvals'].get('design')
    assert await kernel.claim('no-extra-turn', pilot_worker=True) is None
    if parked:
        assert 'invoice.valid' in card['content']['message'] and 'not dispatched' in card['content']['message']
        assert (await sim.item('p1', tid))['item_id'] == card['item_id']
        with pytest.raises(cards.StaleItem):
            await kernel.act('p1', old['item_id'], 'execute')
        async with kernel.db.tx() as c:
            assert (await one(c, "SELECT count(*) AS n FROM core.runs WHERE task_id=%s AND run_type='pm_turn'", (tid,)))['n'] == 2
        await kernel.act('p1', card['item_id'], 'revise', {'text': 'New receipt R2'}, external_event_id='r2')
        assert (await kernel.act('p1', card['item_id'], 'revise', {'text': 'New receipt R2'}, external_event_id='r2'))['action'] == 'duplicate'
        resumed = await kernel.claim('original-task', run_types=('supervisor',))
        assert str(resumed['task_id']) == str(tid) and resumed['input']['reason'] == 'dependency_update'
        assert await kernel.claim('no-second-resume', pilot_worker=True) is None
    elif case == 'external':
        assert cards.waits_for_external_receipt(card) and card['content']['message'] == 'Await vendor response'
    elif case == 'choice':
        assert card['kind'] == 'questions' and not card['content'].get('wait_for_receipt')
    else:
        assert card['kind'] == 'next_step' and card['content']['target_stage'] == 'design'
        assert not card['content']['approve']
    await sim.assert_consistent()


async def test_external_technical_dependency_does_not_expire_as_unanswered(kernel,sim,formal_stage_context):
    tid=await design_ready(formal_stage_context,sim)
    sim.script("supervisor:evaluate",dict(decision="wait_for_receipt",condition="outside source"))
    await sim.step()
    assert not cards.internal_wait(await sim.item('p1'))
    await kernel.expire_idle_tasks(days=0)
    assert (await kernel.get_task(tid))['state']=='awaiting_user'
    await sim.assert_consistent()


async def test_tampered_input_prevents_invocation(kernel,sim,formal_stage_context,fake_harness):
    tid=await design_ready(formal_stage_context,sim)
    await grant_for(kernel,tid)
    run=await staff_call(kernel,sim)
    task=await kernel.get_task(tid)
    uri=task['documents']['solution_design']['ref']['uri']
    path=kernel.settings.data_root/'vaults/p1'/uri.removeprefix('vault://p1/')
    assert path.resolve().is_relative_to(kernel.settings.data_root.resolve())
    path.write_bytes(path.read_bytes()+b' ')
    num=len(fake_harness.calls)
    fake_harness.preflight_review=demo_probe
    out=await execute_pilot_turn(run,formal_stage_context)
    assert out['review_not_started']=='materials_or_scope_changed' and len(fake_harness.calls)==num
    await kernel.complete(run,out)
    assert dc.gates_build(await kernel.get_task(tid))


async def test_pm_gets_redacted_ledger(kernel,sim,formal_stage_context,fake_harness,monkeypatch):
    from assistant_kernel.core.executors import job, common
    monkeypatch.setattr(common,"load_agent",lambda settings,project,role,native:job.load_product_agent(settings,project,role))
    tid=await design_ready(formal_stage_context,sim)
    async with kernel.db.tx() as c:
        await c.execute("""INSERT INTO core.pilot_roles(project_id, role_id, config_sha256)
             SELECT project_id,'pm',config_sha256 FROM core.pilot_roles
             WHERE role_id='review' AND project_id='p1' ON CONFLICT DO NOTHING""")
    sim.script("supervisor:evaluate",dict(decision='ask_staff',ask_staff=dict(role_id='pm',question="check handoffs")))
    await sim.step()
    run=await kernel.claim('pm-worker',pilot_worker=True)
    await submit(formal_stage_context,run,dict(outcome='completed',summary='Ledger checked.'))
    prompt=fake_harness.calls[-1].prompt
    assert "Kernel handoff facts" in prompt and "config_match" in prompt and "body_match" in prompt
    assert 'SAMPLE PRIVATE DRAFT' not in prompt
    await sim.assert_consistent()
