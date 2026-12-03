"""A hired role may use its first assignment only after an approved business trial."""
from datetime import datetime, timezone
from psycopg.types.json import Jsonb

from assistant_kernel.core import machine
from assistant_kernel.core.db import one
from assistant_kernel.core.dispatch import ExecutionContext
from assistant_kernel.core.executors.job import execute_pilot_turn
from .test_personnel import employee, enrolled, propose, spec


async def test_same_first_order_waits_for_exact_skill_trial(kernel, project_files, tmp_path, fake_harness):
    role = 'weekly_checker'
    label = 'exception-check@1'
    await enrolled(kernel, project_files)
    employee(project_files, role)
    item = await propose(kernel, **spec('hire', role, required_skills=[label]))
    await kernel.act('p1', item['item_id'], 'approve')
    async with kernel.db.tx() as c:
        first = await one(c, "SELECT run_id FROM core.runs WHERE purpose='first_assignment'")
    async def claim():
        return await kernel.claim('pilot', pilot_worker=True)
    assert await claim() is None  # missing
    folder = project_files/'agents'/role/'.agents'/'skills'/'exception-check'
    folder.mkdir(parents=True)
    skill_file = folder/'SKILL.md'
    skill_file.write_text('---\nname: exception-check\ndescription: Check exception counts.\nmetadata:\n  version: "1"\n---\nFlag rows with a negative count.\n', encoding='utf-8')
    assert await claim() is None  # installed, no business evidence
    public = tmp_path/'public'
    (public/role).mkdir(parents=True)
    briefs = {}
    ctx = ExecutionContext(kernel, {'settings':kernel.settings,'pilot_public_root':public,'pilot_harness':fake_harness,'pilot_briefs':briefs})
    async def finish(run, summary):
        fake_harness.script('supervisor', {'outcome':'completed','summary':summary})
        await kernel.complete(run, await execute_pilot_turn(run, ctx))
    async with kernel.db.tx() as c:
        job = {'project_id':'p1','job_id':'count','kind':'job','spec':{'type':'agent','id':'count','entry':'agents/'+role}}
        await c.execute("INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha,status) VALUES ('p1','count','job',%s,'abc','enabled')", (Jsonb(job['spec']),))
        ordinary = await machine.enqueue_job(c, job, datetime.now(timezone.utc), manual=True, mutex_key='count')
    briefs[str(ordinary['run_id'])] = 'Count the two rows.'
    run = await claim()
    assert run['run_id'] == ordinary['run_id']
    await finish(run, '2')
    async with kernel.db.tx() as c:
        assert await one(c, "SELECT accepted_run FROM core.pilot_role_work WHERE work_id='job:count'") == {'accepted_run':run['run_id']}
    assert 'Flag rows with a negative count.' not in fake_harness.calls[-1].prompt
    for answer in ('A04', 'A04,A11'):
        trial = await propose(kernel, **spec('verify_skills', role, appointment_id=str(item['item_id']),
            exercise='Return negative row IDs, comma-separated: A04=-2, A07=1, A11=-3.', expected_summary='A04,A11'))
        await kernel.act('p1', trial['item_id'], 'approve')
        run = await claim()
        assert run['purpose'] == 'skill_trial'
        await finish(run, answer)
        assert 'Flag rows with a negative count.' in fake_harness.calls[-1].prompt
        if answer == 'A04':
            assert await claim() is None
    skill_file.write_text(skill_file.read_text('utf-8').replace('Check exception counts.', 'Unapproved change.'), encoding='utf-8')
    member = next(r for r in await kernel.staff_directory('p1') if r['role_id'] == role)
    assert member['skill_briefs'][label] == 'Check exception counts.'
    assert label in member['verified_skills'] and 'pinned_skills' not in member
    run = await claim()
    assert run['run_id'] == first['run_id'] and run['attempt'] == 1
    await finish(run, 'Weekly V3: A04 and A11')
    async with kernel.db.tx() as c:
        accepted = await one(c, 'SELECT accepted_run FROM core.pilot_role_work WHERE work_id=%s', ('appointment:'+str(item['item_id']),))
        assert accepted == {'accepted_run':first['run_id']}
    assert await claim() is None
