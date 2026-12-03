import pytest

from assistant_kernel.core import role_memory


def test_render_archive_is_markdown_and_content_addressed():
    rows = [{'id': '1', 'memory_key': 'report.weeks', 'body': 'Use fiscal weeks.',
             'source_run': 'run-1', 'decision_message': 'message-1'}]
    text = role_memory.render_archive('analyst', rows)
    assert text.startswith('# Approved lessons · analyst\n')
    assert '\n## report.weeks\n\nUse fiscal weeks.\n' in text
    assert role_memory.archive_sha(rows) in text
from .test_r0455 import dispatcher, settle


@pytest.mark.parametrize('mode', [True, 'markdown'])
async def test_role_memory_lifecycle(kernel, dispatcher, fake_harness, project_files, mode):
    from psycopg.types.json import Jsonb
    from assistant_kernel.core import vault_sync
    await kernel.ensure_project('p1')
    async with kernel.db.tx() as c:
        if mode == 'markdown':
            assert kernel.settings.postgres_database.startswith('kernel_core6_test_')
            await c.execute('ALTER TABLE core.role_memory_items RENAME TO unused_memory_table')
        await c.execute('UPDATE core.projects SET settings=settings || %s WHERE project_id=%s', (Jsonb({'role_memory':mode}), 'p1'))
    lesson = 'Use fiscal weeks for the weekly report while the fiscal calendar applies.'
    value = {'key':'report.weeks', 'action':'save', 'body':lesson}

    async def consult(value=None):
        await kernel.receive('p1', role='supervisor', text='Review the reporting method')
        result = {'reply':'Reviewed'}
        if value:
            result['role_memory_proposal'] = value
        fake_harness.script('supervisor', result)
        await settle(dispatcher)
        return fake_harness.calls[-1].prompt

    async def decide(action):
        items = (await kernel.card('p1'))['items']
        card = next(i for i in items if i['content'].get('decision') == 'role_memory')
        await kernel.act('p1', card['item_id'], action)

    await consult(value)
    assert lesson not in (await role_memory.snapshot(kernel,'p1','supervisor'))[1]
    await decide('reject')
    await consult(value)
    await decide('approve')
    assert lesson in await consult()
    await vault_sync._sync_role_archives(kernel, kernel.settings)
    notes = project_files/'agents/supervisor/memory/lessons.md'
    approved = notes.read_text('utf-8')
    assert lesson in approved
    notes.write_text(approved + '\nUnreviewed draft note.', 'utf-8')
    assert 'Unreviewed draft note.' not in (await role_memory.snapshot(kernel, 'p1', 'supervisor'))[1]
    await vault_sync._sync_role_archives(kernel, kernel.settings)
    assert notes.read_text('utf-8') == approved
    assert lesson not in (await role_memory.snapshot(kernel,'p1','pm'))[1]
    assert not (await role_memory.snapshot(kernel,'p2','supervisor'))[1]
    await consult({**value, 'action':'retire', 'body':'Calendar changed.'})
    await decide('approve')
    sha, text = await role_memory.snapshot(kernel,'p1','supervisor')
    assert sha and lesson not in text
    assert text in await consult()


@pytest.mark.parametrize('patch', [{'body':'password: fake'}, {'role':'pm'}, {'key':'../other'}, {'action':'grant'}])
def test_invalid_candidate(patch):
    assert role_memory.proposal({'action':'save','key':'weekly.check','body':'Compare totals.', **patch}) is None


@pytest.mark.parametrize('mode', [True, 'markdown'])
async def test_validation_employee_archive(kernel, project_files, fake_harness, tmp_path, mode):
    import os
    import shutil
    from datetime import datetime, timezone
    from pathlib import Path
    from psycopg.types.json import Jsonb
    from assistant_kernel.core import personnel, machine, vault_sync
    from assistant_kernel.core.executors.job import execute_pilot_turn
    from assistant_kernel.core.dispatch import ExecutionContext
    from .test_personnel import employee, spec

    project = 'kernel-v12-validation'
    await kernel.ensure_project(project)
    vault = tmp_path / 'vaults' / project
    vault.mkdir(parents=True, exist_ok=True)
    source = Path(os.environ['KERNEL_VALIDATION_VAULT']) if 'KERNEL_VALIDATION_VAULT' in os.environ else project_files
    for rel in ['project.yaml', 'agents/pm/config.yaml', 'agents/pm/role.md', 'agents/supervisor/config.yaml', 'agents/supervisor/role.md']:
        dest = vault / rel
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_text((source/rel).read_text('utf-8').replace('p1', project) if source == project_files else (source/rel).read_text('utf-8'), 'utf-8')
    personnel.install_stage_definitions(vault, project)
    async with kernel.db.tx() as c:
        await c.execute('UPDATE core.projects SET settings=settings || %s WHERE project_id=%s', (Jsonb({'role_memory':mode}),project))

    async def staffing(operation):
        await kernel.receive(project, role='supervisor', text='Review validation staffing')
        run = await kernel.claim('control',run_types=('supervisor',))
        await kernel.complete(run, {'reply':'Review', 'propose_personnel':operation})
        item = (await kernel.card(project))['items'][-1]
        await kernel.act(project,item['item_id'],'approve')

    await staffing(spec('enroll',public_background='Synthetic records'))
    root = tmp_path/'public'
    root.mkdir()
    ctx = ExecutionContext(kernel, {'settings':kernel.settings,'pilot_public_root':root,'pilot_harness':fake_harness,'team_project':project})
    lesson = 'Check fiscal week boundaries when using the validation calendar.'
    candidate = {'key':'report.calendar','body':lesson,'action':'save'}
    async def turn(role, expected, proposal=None):
        run = await kernel.claim('pilot',pilot_worker=True)
        assert run and kernel.pilot_assignment(run)[0] == role
        fake_harness.script('supervisor', {'outcome':'completed','summary':'Public report complete.', **({'role_memory_proposal':proposal} if proposal else {})})
        result = await execute_pilot_turn(run,ctx)
        call = fake_harness.calls[-1]
        assert call.physical_session_id is None and (lesson in call.prompt) is expected
        assert 'role_memory_proposal' not in result['pilot_receipt']['work']
        await kernel.complete(run,result)
        return str(run['run_id'])
    async def hire(role):
        employee(vault,role)
        config = vault/'agents'/role/'config.yaml'
        config.write_text(config.read_text().replace('project:p1:',f'project:{project}:'))
        await staffing(spec('hire',role))
    async def decide():
        item = next(i for i in (await kernel.card(project))['items'] if i['content'].get('decision')=='role_memory')
        await kernel.act(project,item['item_id'],'approve')
    async def schedule():
        job = {'project_id':project,'job_id':'weekly','kind':'job','spec':{'id':'weekly','type':'agent','entry':'agents/analyst','prompt':'Check totals','timezone':'UTC'}}
        async with kernel.db.tx() as c:
            await c.execute('INSERT INTO core.jobs(project_id,job_id,kind,spec,manifest_sha) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',(project,'weekly','job',Jsonb(job['spec']),'validation'))
            await machine.enqueue_job(c,job,datetime.now(timezone.utc),manual=True,mutex_key='weekly')
    archive = vault/'agents'
    await hire('analyst')
    source_run = await turn('analyst',False,candidate)
    await vault_sync._sync_role_archives(kernel,kernel.settings)
    notes = archive/'analyst/memory/lessons.md'
    assert lesson not in notes.read_text()
    await decide()
    await vault_sync._sync_role_archives(kernel,kernel.settings)
    archived = notes.read_text()
    assert lesson in archived and source_run in archived
    assert 'role-memory-schema: 1' in archived
    assert 'role-memory-sha: ' in archived
    assert await vault_sync._sync_role_archives(kernel,kernel.settings) == 0
    await hire('editor')
    await turn('editor',False)
    await schedule()
    await turn('analyst',True,dict(candidate,action='retire',body='Calendar replaced.'))
    await decide()
    await vault_sync._sync_role_archives(kernel,kernel.settings)
    assert lesson not in notes.read_text() and lesson not in (archive/'editor/memory/lessons.md').read_text()
    assert 'role-memory-sha: ' in notes.read_text()
    await schedule()
    await turn('analyst',False)
