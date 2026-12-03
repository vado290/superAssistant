"""Linux integration: real dispatcher cancellation, managed writers and DB handoff."""
import asyncio
import os
import sys
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb
from assistant_kernel.core import machine
from assistant_kernel.core.db import lock_project, one
from assistant_kernel.core.dispatch import Dispatcher
from assistant_kernel.core.executors import job
from assistant_kernel.harness.process_control import run_managed_process

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux native writer')


@pytest.mark.parametrize('alter_original', [False, True])
@pytest.mark.parametrize('orphan', [False, True])
async def test_revoked_native_writer(kernel, tmp_path, monkeypatch, alter_original, orphan):
    from assistant_kernel.core import writer_handoff
    from unittest.mock import AsyncMock
    original = writer_handoff.settle
    if orphan:
        monkeypatch.setattr(writer_handoff, 'settle', AsyncMock(return_value=False))
    root = tmp_path / 'public' / 'build'
    root.mkdir(parents=True)
    (root/'user.txt').write_text('original')
    sha = 'a'*64
    directory = {'key':'work', 'path':str(root), 'access':'write', 'purpose':'pilot handoff'}
    async def grant():
        async with kernel.db.tx() as c:
            await lock_project(c, 'p1')
            await machine.grant_directory(c,'p1',directory,reason='test')
    await grant()
    async with kernel.db.tx() as c:
        await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background) VALUES ('p1','test','test')")
        await c.execute("INSERT INTO core.pilot_roles(project_id,role_id,config_sha256) VALUES ('p1','build',%s)",(sha,))
        task = await one(c, """INSERT INTO core.tasks(project_id,kind,origin,goal,stage,state)
            VALUES ('p1','delivery','user','Exercise writer handoff','build','pm') RETURNING task_id""")
        ids=[]
        for _ in range(2):
            row = await one(c, """INSERT INTO core.runs(project_id,task_id,run_type,input,mutex_key)
                VALUES ('p1',%s,'pm_turn',%s,'writers') RETURNING run_id""",
                (task['task_id'], Jsonb({'stage': 'build'})))
            ids.append(str(row['run_id']))
    config = SimpleNamespace(agent_id='build',config_sha256=sha, role_text='test',skills_text='',model='test',provider='test',
        timeout_seconds=20,reasoning_effort=None,model_context_window_tokens=None,model_auto_compact_token_limit=None,
        selected_skill_paths=(),disabled_skill_paths=())
    monkeypatch.setattr(job,'load_product_agent',lambda *args:config)
    pids=[]
    class NativeFixture:
        async def run_turn(self, request):
            async def started(pid,ticks):
                pids.append(pid)
                await request.process_started_callback(pid,ticks)
            first = not pids
            # Parent reaps its child on shutdown. Both live in the process group owned by Worker.
            code = ("import subprocess,sys,time,signal,os; from pathlib import Path; "
                    "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); "
                    "signal.signal(signal.SIGTERM,lambda *_:(p.wait(timeout=2),sys.exit(0))); "
                    + ("Path('user.txt').write_text('changed'); " if alter_original else '') +
                    "Path('candidate.txt').write_text(str(p.pid)); time.sleep(30)") if first else (
                    "from pathlib import Path; Path('successor.txt').write_text('accepted workspace')")
            await run_managed_process(sys.executable,'-c',code,cwd=str(request.cwd),timeout_seconds=15,
                                      cancel_event=request.cancel_event,on_started=started)
            return SimpleNamespace(physical_session_id='fixture-thread',final_text='{"outcome":"completed","summary":"done"}',metadata={})
    pool=Dispatcher(kernel,{},pilot_worker=True,lease_seconds=3,services={'settings':kernel.settings,
        'pilot_public_root':root.parent,'pilot_briefs':{i:'synthetic' for i in ids},'pilot_harness':NativeFixture()})
    run=await pool.claim_and_start()
    assert run and run['task_id'] == task['task_id'] and 'pilot_binding' in run, 'Writer run was not claimed'
    async def wait_for_draft():
        while not (root/'candidate.txt').is_file():
            await asyncio.sleep(.02)
    await asyncio.wait_for(wait_for_draft(), 8)
    child=int((root/'candidate.txt').read_text())
    assert await kernel.revoke_grant('p1','work')
    assert not await kernel.heartbeat(run)
    assert await kernel.claim('early',pilot_worker=True) is None
    await pool.drain(8)
    assert not pool.inflight
    if orphan:
        monkeypatch.setattr(writer_handoff, 'settle', original)
        domain = writer_handoff.process_domain
        monkeypatch.setattr(writer_handoff, 'process_domain', lambda: None)
        assert not await writer_handoff.recover_revoked(kernel, run['run_id'])
        monkeypatch.setattr(writer_handoff, 'process_domain', domain)
        assert await writer_handoff.recover_revoked(kernel, run['run_id']) == (not alter_original)
        assert not await writer_handoff.recover_revoked(kernel, run['run_id'])
    for pid in (child,pids[0]):
        with pytest.raises(ProcessLookupError): os.kill(pid,0)
    async with kernel.db.tx() as c:
        w=await one(c,'SELECT * FROM core.pilot_writers WHERE run_id=%s',(run['run_id'],))
        assert w['revoked'] and w['evidence']['group_exited']
        assert w['evidence']['changes']['candidate.txt']['before'] is None
        assert bool(w['released_at']) != alter_original
    assert await kernel.claim('without-grant',pilot_worker=True) is None
    await grant()
    if alter_original:
        assert (root/'user.txt').read_text()=='changed'
        assert await kernel.claim('unsafe',pilot_worker=True) is None
    else:
        assert (root/'user.txt').read_text()=='original'
        assert (root/'candidate.txt').read_text()==str(child)
        successor=await pool.claim_and_start()
        assert successor and successor['run_id']!=run['run_id']
        await pool.drain(8)
        assert (root/'successor.txt').read_text()=='accepted workspace'
        async with kernel.db.tx() as c:
            new=await one(c,'SELECT grant_id FROM core.pilot_writers WHERE run_id=%s',(successor['run_id'],))
            assert new['grant_id']!=w['grant_id']
