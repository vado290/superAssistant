"""Synthetic owner, no network. Cover the model boundary as well as event projection."""
from datetime import datetime, timedelta, timezone
import json

import pytest
from psycopg.types.json import Jsonb

from assistant_kernel.core import machine, project_memory as mem, vault_sync
from assistant_kernel.core.db import one
from assistant_kernel.core.kernel import Kernel
from assistant_kernel.core.executors import digest
from assistant_kernel.core.dispatch import ExecutionContext
from .sim import pm, report

NOW = datetime(2026,12,30,12,tzinfo=timezone.utc)
OWNER = 'owner'


async def enable(k, **extra):
    async with k.db.tx() as c:
        await c.execute("UPDATE core.projects SET settings=%s WHERE project_id='p1'",
            (Jsonb(dict(project_memory={'owner_id':OWNER,**extra},weekly_evolution=True)),))


async def say(k, sim, *facts, channel='discord', who=OWNER):
    msg=await k.receive('p1',role='supervisor',channel=channel,user_id=who,text='Check the report')
    sim.script('supervisor:consult',dict(reply='Checked',memory=list(facts)))
    run=await sim.step()
    return msg['message_id'],run


def rule(text,kind='correction',**fields):
    return dict(kind=kind,key='daily',text=text,**fields)


def follow(at=NOW):
    return rule('Check net figures','followup',zone='UTC',at=at.isoformat(),evidence='Ledger',next='Compare')


def review(**kw):
    values=dict(evidence='ledger 7',conclusion='same result',counterexample='Missing fee',next='Done',
                decision=False,report=False)
    return pm('completed',report=report('improvement_proposal','b'*64,effect_reviews=[]),
              review_result={**values,**kw})


async def test_sources_latest_exception_and_pending_sync(kernel,sim,project_files):
    await enable(kernel)
    _,old=await say(kernel,sim,rule('short'))
    await say(kernel,sim,rule('include evidence',strategy=True))
    until=NOW+timedelta(days=1)
    await say(kernel,sim,rule('today only','exception',at=until.isoformat(),zone='UTC'))
    async with kernel.db.tx() as c:
        await mem.record(c,old,dict(memory=[rule('replayed old value')]))
        active=await mem.view(c,'p1',OWNER,now=NOW)
        expired=await mem.view(c,'p1',OWNER,now=until)
    assert 'today only' in active and 'today only' not in expired
    assert 'include evidence' in expired and 'short' not in active and 'replayed' not in expired
    assert await vault_sync._apply_profile_observations(kernel,kernel.settings)==2
    assert await vault_sync._apply_profile_observations(kernel,kernel.settings)==0
    text=await kernel.memory_page('p1',OWNER)
    assert text.count('include evidence')==1 and 'short' not in text
    assert 'pending formal revision' in text
    assert 'include evidence' in await digest.evolution_material(kernel,kernel.settings,'p1',
                                     run=dict(run_type='pm_turn',input={}))
    assert not await mem.pending_strategy(kernel,'p1',dict(run_type='pm_turn',input={},pilot_binding={'id':1}))


async def test_owner_only_and_malformed(kernel,sim):
    await enable(kernel)
    await say(kernel,sim,rule('external'),channel='api')
    await say(kernel,sim,rule('stranger'),who='other')
    await say(kernel,sim,rule('missing offset','exception'),False,rule('keep me','idea'))
    await say(kernel,sim,rule('bad','followup',at='bad'))
    own=await kernel.memory_page('p1',OWNER)
    assert 'keep me' in own and 'stranger' not in own and 'external' not in own and 'need review' in own
    assert 'keep me' not in await kernel.memory_page('p1','other')
    assert 'keep me' not in await kernel.memory_page('p2',OWNER)
    await enable(kernel,owner_id='replacement')
    assert 'keep me' not in await kernel.memory_page('p1',OWNER)


async def test_owner_pages_not_persisted(kernel,sim):
    await enable(kernel)
    for i in range(4):
        await say(kernel,sim,dict(kind='idea',key='key'+str(i),text='x'*720))
    page=await kernel.memory_page('p1',OWNER)
    assert '1/2' in page and len(page)<1900 and '2/2' in await kernel.memory_page('p1',OWNER,2)
    async with kernel.db.tx() as c:
        for table in ('messages','runs','task_events'):
            assert not await one(c,f"SELECT 1 FROM core.{table} a WHERE a::text LIKE '%%Project memory ·%%'")
    assert not list(kernel.settings.data_root.rglob('*memory*'))


async def test_followup_is_once_accepted_and_verified(kernel,sim):
    await enable(kernel)
    mid,_=await say(kernel,sim,follow())
    await mem.schedule(kernel,NOW)
    assert not await kernel.active_task('p1')
    await enable(kernel,approved_reviews={'daily':mid})
    await mem.schedule(kernel,NOW-timedelta(seconds=1))
    assert not await kernel.active_task('p1')
    await mem.schedule(kernel,NOW)
    restarted=Kernel(kernel.settings,triage=False)
    await mem.schedule(restarted,NOW+timedelta(days=30))
    task=await kernel.active_task('p1')
    assert 'queued' in await kernel.memory_page('p1',OWNER)
    run=await restarted.claim('pm')
    assert 'accepted' in await kernel.memory_page('p1',OWNER)
    await kernel.complete(run,review())
    await kernel.complete(await kernel.claim('check'),dict(decision='propose_complete',review_verified=True))
    await mem.schedule(kernel,NOW+timedelta(days=31))
    assert (await sim.task(task['task_id']))['state']=='completed'
    assert 'same result' in await kernel.memory_page('p1',OWNER)
    assert not await kernel.active_task('p1') and not await kernel.card('p1')
    async with kernel.db.tx() as c:
        assert not await one(c,"SELECT 1 FROM core.messages WHERE direction='outbound' AND task_id=%s",(task['task_id'],))


@pytest.mark.parametrize('mode',['revoked','cancelled','rescheduled','unverified'])
async def test_recheck_each_boundary(kernel,sim,mode):
    await enable(kernel)
    mid,_=await say(kernel,sim,follow())
    await enable(kernel,approved_reviews={'daily':mid})
    if mode=='cancelled':
        await say(kernel,sim,rule('cancel','cancel'))
    if mode=='rescheduled':
        await say(kernel,sim,follow(NOW+timedelta(days=2)))
    await mem.schedule(kernel,NOW)
    if mode in ('cancelled','rescheduled'):
        assert not await kernel.active_task('p1')
        return
    if mode=='revoked':
        await enable(kernel)
        assert not await kernel.claim('pm')
        assert not await kernel.active_task('p1')
        return
    await kernel.complete(await kernel.claim('pm'), review(evidence=''))
    await kernel.complete(await kernel.claim('sup'),dict(decision='propose_complete',review_verified=True))
    assert (await kernel.active_task('p1'))['state']=='awaiting_user'
    assert 'same result' not in await kernel.memory_page('p1',OWNER)


@pytest.mark.parametrize('mode',['quiet','report','decision'])
async def test_weekly_close(kernel,sim,mode):
    await enable(kernel)
    task=await kernel.start_evolution('p1',origin='schedule',idempotency_key='evolution:p1:2026-W52')
    sim.script('pm_turn',review(report=mode=='report',decision=mode=='decision'))
    sim.script('supervisor:evaluate',dict(decision='propose_complete',review_verified=True))
    await sim.drain()
    assert bool(await kernel.card('p1')) == (mode=='decision')
    async with kernel.db.tx() as c:
        delivered=await one(c,"SELECT body FROM core.messages WHERE task_id=%s AND direction='outbound'",(task['task_id'],))
    assert bool(delivered)==(mode=='report')


async def test_triage_and_direct_card(kernel,sim,project_files,fake_harness):
    from assistant_kernel.core.executors.pm import execute_pm
    await enable(kernel)
    kernel.triage=True
    await kernel.receive('p1',role='pm',channel='discord',user_id=OWNER,text='Keep evidence')
    sim.script('triage',dict(decision='chat',reply='OK',memory=[rule('new evidence')]))
    await sim.step()
    kernel.triage=False
    await kernel.receive('p1',role='pm',channel='discord',user_id=OWNER,text='Prepare a report')
    from .sim import next_step,relay
    sim.script('supervisor:evaluate',next_step('requirements'),relay('a'))
    await sim.step()
    await kernel.act('p1',(await sim.item('p1'))['item_id'],'execute')
    sim.script('pm_turn',pm('needs_input',questions=[dict(id='a',text='Which city?')]))
    await sim.drain()
    await kernel.act('p1',(await sim.item('p1'))['item_id'],'submit',{'answers':{'c_a':'Paris'}},user_id=OWNER)
    run=await kernel.claim('pm')
    fake_harness.script('pm',dict(outcome='needs_input',questions=[dict(id='city',text='City?')],
                                  summary='Checked',memory=[rule('Paris always')]))
    result=await execute_pm(run,ExecutionContext(kernel,dict(settings=kernel.settings,harness=fake_harness)))
    assert 'new evidence' in fake_harness.calls[-1].prompt
    await kernel.complete(run,result)
    assert 'Paris always' in await kernel.memory_page('p1',OWNER)


async def test_recent_correction_rechecks_instead_of_approving(kernel,sim):
    from .sim import next_step
    await enable(kernel)
    await kernel.receive('p1',role='pm',channel='discord',user_id=OWNER,text='Make report')
    sim.script('supervisor:evaluate',next_step('requirements'))
    await sim.step()
    current=await sim.item('p1')
    await say(kernel,sim,rule('Do not use the old sync'))
    outcome=await kernel.act('p1',current['item_id'],'execute',user_id=OWNER)
    assert outcome['action']=='recheck'
    assert (await kernel.claim('check'))['input']['reason']=='revise'


async def test_only_last_text_uses_one_existing_turn(kernel,sim):
    await enable(kernel,check_last_input=True)
    await kernel.receive('p1',role='pm',channel='discord',user_id=OWNER,text='Review')
    sim.script('supervisor:evaluate',dict(decision='propose_complete'))
    await sim.step()
    action=await kernel.act('p1',(await sim.item('p1'))['item_id'],'approve',{'text':'Follow up next month'},user_id=OWNER)
    assert action['action']=='approve'
    run=await kernel.claim('owner')
    assert run['input']['memory_only'] and run['max_attempts']==1
    await kernel.complete(run,dict(memory=[follow()],propose_new_task={'goal':'never'}))
    assert 'authorization pending' in await kernel.memory_page('p1',OWNER)
    assert not await kernel.claim('extra') and not await kernel.card('p1')


async def test_weekly_reawakened_by_pending_diff(kernel,sim):
    await enable(kernel)
    await say(kernel,sim,rule('Use the net figure',strategy=True))
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.messages SET created_at=now()-interval '60 days'")
    due=datetime(2027,1,10,6,tzinfo=timezone.utc)
    assert await kernel.schedule_evolution(due)==['p1']
    assert not await kernel.schedule_evolution(due)


async def test_read_only_followup_through_both_model_adapters(kernel,sim,project_files,fake_harness):
    from assistant_kernel.core.executors.pm import execute_pm
    from assistant_kernel.core.executors.supervisor import execute_supervisor
    await enable(kernel)
    mid,_=await say(kernel,sim,follow())
    await enable(kernel,approved_reviews={'daily':mid})
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.projects SET settings=settings || '{\"weekly_evolution\":false}' WHERE project_id='p1'")
    await mem.schedule(kernel,NOW)
    task=await kernel.active_task('p1')
    ctx=ExecutionContext(kernel,dict(settings=kernel.settings,harness=fake_harness))
    run=await kernel.claim('worker')
    fake_harness.script('pm',dict(outcome='completed',summary='Check',review_result=review()['review_result'],
        document=dict(kind='improvement_proposal',markdown='## 上期效果复核\n[]')))
    result=await execute_pm(run,ctx)
    assert 'Check net figures' in fake_harness.calls[-1].prompt
    assert 'approved_reviews' not in fake_harness.calls[-1].prompt
    await kernel.complete(run,result)
    control=await kernel.claim('worker')
    fake_harness.script('supervisor',dict(decision='propose_complete',review_verified=True))
    evaluated=await execute_supervisor(control,ctx)
    assert 'ledger 7' in fake_harness.calls[-1].prompt
    await kernel.complete(control,evaluated)
    assert (await sim.task(task['task_id']))['state']=='completed'


async def test_no_authorization_from_model_or_plain_conversation(kernel,sim):
    await enable(kernel)
    for _ in range(2):
        await say(kernel,sim,{**follow(),'approved':True,'owner':'someone else'})
    await mem.schedule(kernel,NOW)
    assert not await kernel.active_task('p1')
    assert 'authorization pending' in await kernel.memory_page('p1',OWNER)
