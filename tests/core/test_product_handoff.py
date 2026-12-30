"""Product job handoff through Kernel.complete, the persistent card and Kernel.act."""
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb

from assistant_kernel.core import cards, machine
from assistant_kernel.core.db import one
from assistant_kernel.core.executors.job import JobFailed, parse_agent_result
from assistant_kernel.core.kernel import Kernel


@pytest.mark.parametrize('text', ['Which date?', '{}', '{"outcome":"needs_pm","question":"date?"}'])
def test_incomplete_output(text):
    with pytest.raises(JobFailed):
        parse_agent_result(text)


def test_report_output():
    assert parse_agent_result('{"outcome":"completed","summary":"10 sales"}')['summary'] == '10 sales'


async def occurrence(kernel, day, *, stale=False):
    spec = {'type': 'agent', 'entry': 'agents/analyst', 'prompt': 'Count sales', 'post_result': 'supervisor'}
    async with kernel.db.tx() as c:
        job = await one(c, """INSERT INTO core.jobs(project_id, job_id,kind,spec,manifest_sha)
            VALUES ('p1','daily','job',%s,'test') ON CONFLICT (project_id,job_id) DO UPDATE SET spec=excluded.spec
            RETURNING *""", (Jsonb(spec),))
        await machine.enqueue_job(c, job, day, manual=False, mutex_key='job:p1:daily')
    run = await kernel.claim('test-worker', run_types=('job',))
    if stale:
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.jobs SET status='retired' WHERE project_id='p1'")
    await kernel.complete(run, parse_agent_result('{"outcome":"needs_pm","question":"Which date?",'
                                                 '"progress":"Loaded sales. Nothing sent."}'))
    return run['run_id']


async def test_overnight_answer_restart_and_delivery(kernel, kernel_settings):
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    first = await occurrence(kernel, yesterday)
    second = await occurrence(kernel, yesterday + timedelta(days=1))
    restarted = Kernel(kernel_settings, triage=False)
    items = (await restarted.card('p1'))['items']
    assert {i['target']['id'] for i in items} == {str(first), str(second)}
    item = next(i['item_id'] for i in items if i['target']['id'] == str(first))
    async with restarted.db.tx() as c:
        await c.execute("UPDATE core.projects SET settings=settings || '{\"operation_execution\":true}' WHERE project_id='p1'")
    values = {'answers': {'decision': 'Use payment date'}}
    reply = await restarted.act('p1', item, 'submit', values, external_event_id='reply:1')
    assert (await restarted.act('p1', item, 'submit', values, external_event_id='reply:1'))['action'] == 'duplicate'
    with pytest.raises(cards.StaleItem):
        await restarted.act('p1', item, 'submit', values, external_event_id='reply:2')
    task = await restarted.get_task(reply['task_id'])
    assert task['source_ref'] == f'product-run:{first}' and 'Use payment date' in task['goal']
    assert yesterday.isoformat() in task['goal'] and task['stage'] == 'operate'
    pm = await restarted.claim('pm-worker', run_types=('pm_turn',))
    await restarted.complete(pm, {'outcome':'completed','summary':'10 sales by payment date',
        'report':{'kind':'operation_report','sha256':'test','operation_checked':True,'ref':'daily-report.md'}})
    async with restarted.db.tx() as c:
        assert (await one(c, 'SELECT count(*) n FROM core.tasks'))['n'] == 1
        row = await one(c, 'SELECT status,result FROM core.runs WHERE run_id=%s', (first,))
        assert row['status'] == 'handed_off' and row['result']['answer'] == 'Use payment date'
        resolution = row['result']['resolution']
        assert resolution['state'] == 'completed' and resolution['report']['ref'] == 'daily-report.md'
        msg = resolution['delivery_message_id']
        final = await one(c, "SELECT role,body FROM core.messages WHERE body ? 'product_result_run'")
        assert final['role'] == 'supervisor' and '10 sales by payment date' in final['body']['text']
        assert (await one(c,'SELECT result FROM core.runs WHERE run_id=%s',(second,)))['result']['handoff_state'] == 'awaiting_answer'
    assert await restarted.begin_delivery(msg)
    assert await restarted.begin_delivery(msg) is None
    async with restarted.db.tx() as c:
        await c.execute("UPDATE core.messages SET body=body || jsonb_build_object('sending_at', now()-interval '1 hour') WHERE message_id=%s", (msg,))
    assert await restarted.begin_delivery(msg) is None
    async with restarted.db.tx() as c:
        assert (await one(c,'SELECT body FROM core.messages WHERE message_id=%s',(msg,)))['body']['delivery_unknown']


@pytest.mark.parametrize('action', ['stop','revise','retired'])
async def test_other_handoff_routes(kernel, action):
    rid = await occurrence(kernel, datetime.now(timezone.utc), stale=action == 'retired')
    card = await kernel.card('p1')
    if action == 'retired':
        assert card is None
        return
    item = card['items'][0]['item_id']
    reply = await kernel.act('p1', item, action, {'text':'Use order date'})
    if action == 'revise':
        task = await kernel.get_task(reply['task_id'])
        assert task['execution_mode'] == 'standard' and 'Use order date' in task['goal']
    else:
        assert not reply['task_id']
        async with kernel.db.tx() as c:
            assert (await one(c,'SELECT result FROM core.runs WHERE run_id=%s',(rid,)))['result']['handoff_state'] == 'stopped'


async def test_internal_job_handoff_records_dependency_without_user_or_auto_task(kernel):
    now = datetime.now(timezone.utc)
    spec = {"type": "agent", "entry": "agents/analyst", "prompt": "Check feed"}
    async with kernel.db.tx() as conn:
        job = await one(conn, """INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha)
            VALUES ('p1','feed','job',%s,'test') RETURNING *""", (Jsonb(spec),))
        await machine.enqueue_job(conn, job, now, manual=False, mutex_key="job:p1:feed")
    run = await kernel.claim("worker", run_types=("job",))
    result = parse_agent_result('{"outcome":"needs_pm","handoff":"internal","question":"Feed maintenance",'
                                '"progress":"Provider unavailable"}')
    await kernel.complete(run, result)
    assert await kernel.card("p1") is None
    async with kernel.db.tx() as conn:
        saved = await one(conn, "SELECT status,result FROM core.runs WHERE run_id=%s", (run["run_id"],))
        assert saved["status"] == "handed_off" and saved["result"]["handoff_state"] == "dependency"
        assert not await one(conn, "SELECT 1 FROM core.tasks")
        assert await one(conn, "SELECT 1 FROM core.task_events WHERE kind='job_result' AND run_id=%s",
                         (run["run_id"],))
