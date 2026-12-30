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
    assert resumed['run_type'] == 'supervisor' and resumed['input']['reason'] == 'dependency_update'
    assert resumed['input']['condition'] == condition and 'unanswered' not in resumed['input']
    assert resumed['input']['text'] == 'Proceed with offline implementation only'
    assert await kernel.claim('pm', run_types=('pm_turn',)) is None


async def _approved_candidate(kernel, sim, bundle):
    from .test_scenarios import start_task, to_build
    from .sim import pm, report

    tid = await start_task(kernel, sim)
    await to_build(kernel, sim, tid)
    sim.script("pm_turn", pm("ready_for_validation",
                             report=report("implementation_report", "i1", bundle_sha=bundle)))
    await sim.step()
    sim.script("validation", {"passed": True})
    run = await sim.step()
    return tid, run


async def test_wait_accepts_only_passing_current_candidate_once(kernel, sim):
    from psycopg.types.json import Jsonb
    from assistant_kernel.core.db import one
    bundle = "a" * 64
    tid, original = await _approved_candidate(kernel, sim, bundle)
    await _record_validation(kernel, tid, False)
    sim.script('supervisor:evaluate', {'decision':'wait_for_receipt','condition':'Candidate validation',
                                       'receipt_kind':'candidate_validation','bundle_sha':bundle})
    evaluation = await sim.step()
    card = await sim.item('p1')
    # Simulate an already-open form issued before technical waits stopped exposing run IDs.
    from assistant_kernel.core import cards
    card["content"]["questions"] = [{"id": "receipt_run", "text": "Legacy run ID", "required": True}]
    receipts = []
    async with kernel.db.tx() as c:
        await cards.replace_task_item(c, "p1", tid, card)
        for version, passed in [('b'*64, True), (bundle, False), (bundle, True)]:
            receipt = await one(c, '''INSERT INTO core.runs(project_id,task_id,run_type,status,ended_at,input,result,base)
                VALUES ('p1',%s,'validation','succeeded',clock_timestamp(),%s,%s,%s) RETURNING run_id''',
                (tid,Jsonb({'bundle_sha':version}),Jsonb({'passed':passed}), Jsonb(original['base'])))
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


@pytest.mark.parametrize("latest_passed", [True, False])
async def test_kernel_uses_only_latest_matching_validation_without_asking_for_id(kernel, sim, latest_passed):
    from psycopg.types.json import Jsonb
    from assistant_kernel.core import cards
    from assistant_kernel.core.db import one

    bundle = "a" * 64
    tid, original = await _approved_candidate(kernel, sim, bundle)
    async with kernel.db.tx() as conn:
        for index, (version, passed) in enumerate([(bundle, True), (bundle, latest_passed), ("other", True)]):
            row = await one(conn, """INSERT INTO core.runs(project_id,task_id,run_type,status,ended_at,input,result,base)
                VALUES ('p1',%s,'validation','succeeded',now()+make_interval(secs=>%s),%s,%s,%s) RETURNING run_id""",
                (tid, index, Jsonb({"bundle_sha": version}), Jsonb({"passed": passed}), Jsonb(original["base"])))
            if index == 1:
                latest = str(row["run_id"])
    wait = dict(decision="wait_for_receipt", condition="Kernel validation",
                receipt_kind="candidate_validation", bundle_sha=bundle)
    sim.script("supervisor:evaluate", wait)
    await sim.step()
    if latest_passed:
        assert await kernel.card("p1") is None
        resumed = await kernel.claim("worker")
        assert resumed["input"] == {"reason": "validation_passed", "validation_run_id": latest}
        await kernel.complete(resumed, wait)
    # A repeat request must never cause an evaluation loop. A stale pass must never release a newer failure.
    assert not cards.actionable(await kernel.card("p1"))
    assert cards.dependency(await sim.item("p1"))
    assert not await kernel.claim("worker")
    assert set((await sim.task(tid))["approvals"]) == {"requirements", "design"}
    await sim.assert_consistent()


@pytest.mark.parametrize("folder", ["formal-restored-20261226", None])
async def test_internal_manifest_resumes_once_without_a_user(kernel, kernel_settings, sim, folder):
    import asyncio
    import hashlib
    from assistant_kernel.core.executors.supervisor import render_reason
    from assistant_kernel.core.vault_sync import _sync_internal_receipts

    tid = (await kernel.receive("p1", role="pm", text="Check the approved environment"))["task_id"]
    spec = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await the maintainer")
    relative = (folder or "handoff") + "/SHA256SUMS.txt"
    uri = "workspace://run_work/" + relative
    if folder:
        spec["receipt_manifest"] = uri
    again = dict(spec, condition="Same dependency described in different words")
    if folder:
        again["receipt_manifest"] = "workspace://run_work/second-path/SHA256SUMS.txt"
    sim.script("supervisor:evaluate", spec, again)
    await sim.step()
    assert cards.actionable(await kernel.card("p1")) == []

    async def sync():
        return await _sync_internal_receipts(kernel, kernel_settings)

    dest = kernel_settings.data_root / "vaults" / "p1" / "runs" / str(tid) / "work" / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"unfinished")
    assert await sync() == 0
    receipt = b"a"*64 + b"  private-filename.txt\n"
    dest.write_bytes(receipt)
    assert sum(await asyncio.gather(sync(), sync())) == 1
    ev = await sim.step()
    assert ev["run_type"] == "supervisor" and ev["input"]["reason"] == "dependency_update"
    assert ev["input"]["producer_manifest"] == {"uri": uri, "sha256": hashlib.sha256(receipt).hexdigest()}
    assert "private-filename" not in render_reason(ev["input"]) and uri in render_reason(ev["input"])
    assert not ev["input"].get("answers") and not (await sim.task(tid))["approvals"]
    if folder:
        dest = dest.parent.parent / "second-path" / dest.name
        dest.parent.mkdir()
    dest.write_bytes(receipt)
    for _ in range(3):
        assert await sync() == 0
        assert cards.actionable(await kernel.card("p1")) == []
    assert await kernel.claim("no-duplicate") is None
    dest.write_bytes(b"b"*64 + b"  next.txt\n")
    assert await sync() == 1
    assert (await kernel.claim("new-result"))["run_type"] == "supervisor"
    await sim.assert_consistent()


async def test_manifest_never_consumes_an_owner_question(kernel, kernel_settings, sim):
    from assistant_kernel.core.vault_sync import _sync_internal_receipts

    tid = (await kernel.receive("p1", role="pm", text="Confirm the scope"))["task_id"]
    sim.script("supervisor:evaluate", dict(decision="ask_user", questions=[{"id":"q","text":"Which scope?"}]))
    await sim.step()
    original = await sim.item("p1", tid)
    assert cards.actionable(await kernel.card("p1")) == [original]
    path = kernel_settings.data_root / "vaults" / "p1" / "runs" / str(tid) / "work/handoff/SHA256SUMS.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"c"*64 + b"  result.txt\n")
    assert await _sync_internal_receipts(kernel, kernel_settings) == 0
    assert await sim.item("p1", tid) == original
    assert await kernel.claim("no-answer") is None


async def test_receipt_stays_in_the_original_project_and_cursor(kernel, kernel_settings, sim):
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    from assistant_kernel.core.db import lock_project

    tid = (await kernel.receive("p1", role="pm", text="Verify current input"))["task_id"]
    uri = "workspace://run_work/check/SHA256SUMS.txt"
    wait = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await source", receipt_manifest=uri)
    sim.script("supervisor:evaluate", wait, wait)
    await sim.step()
    original = await sim.item("p1", tid)
    other = kernel_settings.data_root / "vaults/p2/runs" / str(tid) / "work/check"
    other.mkdir(parents=True)
    (other/"SHA256SUMS.txt").write_bytes(b"d"*64 + b"  result.txt\n")
    work = kernel_settings.data_root / "vaults/p1/runs" / str(tid) / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work/"check").symlink_to(other, target_is_directory=True)
    assert await _sync_internal_receipts(kernel, kernel_settings) == 0
    await kernel.receive("p1", role="pm", text="A newer correction")
    await sim.step()
    replacement = await sim.item("p1", tid)
    assert original["item_id"] != replacement["item_id"]
    async with kernel.db.tx() as c:
        await lock_project(c, "p1")
        assert not await machine.resume_background_receipt(c, "p1", tid, original, (uri, "e"*64))
    assert await sim.item("p1", tid) == replacement
    await sim.assert_consistent()


async def test_legacy_internal_handoff_and_stale_bundle(kernel, kernel_settings, sim):
    import os
    from datetime import datetime
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    from psycopg.types.json import Jsonb

    tid = (await kernel.receive("p1", role="pm", text="Resume the maintenance handoff"))["task_id"]
    spec = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await a local receipt")
    sim.script("supervisor:evaluate", spec)
    await sim.step()
    card = await sim.item("p1", tid)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.tasks SET documents=documents || %s WHERE task_id=%s",
                        (Jsonb({"implementation_report":{"bundle_sha":"git:new"}}), tid))
    dest = kernel_settings.data_root / "vaults/p1/runs" / str(tid) / "work/handoff/SHA256SUMS.txt"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"d"*64 + b"  result.txt\n")
    # The legacy binding, rather than filesystem clock resolution, is under test.
    since = datetime.fromisoformat(card["created_at"]).timestamp()
    os.utime(dest, (since + 2, since + 2))
    assert dest.stat().st_mtime > since
    assert await _sync_internal_receipts(kernel, kernel_settings) == 0
    # A pre-upgrade wait has a basis but no bundle field, summary or registered delivery path.
    card["content"]["receipt_requirement"].pop("bundle_sha")
    card["content"].pop("summary")
    async with kernel.db.tx() as c:
        await cards.replace_task_item(c, "p1", tid, card)
    # Removing a field cannot turn an unproven candidate into a current one.
    assert await _sync_internal_receipts(kernel, kernel_settings) == 0
    assert not await kernel.claim("check-only")
    assert await sim.item("p1", tid) == card
    assert not (await sim.task(tid))["documents"].get("validation")
    await sim.assert_consistent()


@pytest.mark.parametrize("offset_us", [-1, 0, 1])
async def test_default_manifest_strict_time_boundary(kernel, kernel_settings, sim, offset_us):
    import os
    from datetime import datetime, timedelta, timezone
    from assistant_kernel.core.vault_sync import _sync_internal_receipts

    tid = (await kernel.receive("p1", role="pm", text="Check proof"))["task_id"]
    wait = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await proof")
    sim.script("supervisor:evaluate", wait, wait)
    await sim.step()
    card = await sim.item("p1", tid)
    dest = kernel_settings.data_root / "vaults/p1/runs" / str(tid) / "work/handoff/SHA256SUMS.txt"
    dest.parent.mkdir(parents=True)
    temp = dest.with_suffix(".tmp")
    temp.write_bytes(b"a" * 64 + b"  result.txt\n")
    # Use a representable instant even on mounts that truncate explicit utime calls.
    stamp = int(datetime.fromisoformat(card["created_at"]).timestamp()) * 1_000_000_000
    os.utime(temp, ns=(stamp, stamp))
    temp.replace(dest)
    actual = dest.stat().st_mtime_ns
    assert actual == stamp
    delivered = datetime.fromtimestamp(actual // 1_000_000_000, timezone.utc)
    since = delivered - timedelta(microseconds=offset_us)
    card["created_at"] = since.isoformat()
    async with kernel.db.tx() as c:
        await cards.replace_task_item(c, "p1", tid, card)
    assert await _sync_internal_receipts(kernel, kernel_settings) == int(offset_us > 0)
    if offset_us > 0:
        run = await sim.step()
        assert run["input"]["wait_since"] == card["created_at"]
        assert run["input"]["producer_manifest"]["uri"] == "workspace://run_work/handoff/SHA256SUMS.txt"
    else:
        assert await sim.item("p1", tid) == card
    assert not await _sync_internal_receipts(kernel, kernel_settings)
    assert not await kernel.claim("duplicate")
    await sim.assert_consistent()


async def test_repeated_pm_image_is_one_update_and_real_correction_resumes(kernel, kernel_settings, sim):
    from .test_image_input import stored

    tid = (await kernel.receive("p1", role="pm", text="Verify the handoff"))["task_id"]
    wait = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await a missing result")
    sim.script("supervisor:evaluate", wait, wait, wait, wait)
    await sim.step()
    ref = stored(kernel_settings)
    async def send(event, text="", image=ref):
        return await kernel.receive("p1", role="pm", channel="pm", text=text, external_event_id=event, images=[image])

    await send("first")
    first = await sim.step()
    assert first["input"]["reason"] == "dependency_update" and str(first["task_id"]) == str(tid)
    parked = await sim.item("p1", tid)
    await send("re-upload", image=dict(ref, filename="renamed.png"))
    assert await sim.item("p1", tid) == parked
    assert await kernel.claim("no-repeat") is None
    await send("correction", "Change the column label")
    edit = await sim.step()
    assert edit["input"]["text"] == "Change the column label"
    await send("copy", "  Change  the column label  ")
    assert await kernel.claim("no-repeat-correction") is None
    await send("new-image", "Change the column label", stored(kernel_settings, "blue"))
    changed = await sim.step()
    assert changed["input"]["reason"] == "dependency_update"
    assert not (await sim.task(tid))["approvals"]
    assert not cards.actionable(await kernel.card("p1"))
    await sim.assert_consistent()


async def _park_old_validation(kernel, sim):
    bundle = "a" * 64
    tid, original = await _approved_candidate(kernel, sim, bundle)
    wait = dict(decision='wait_for_receipt',receipt_kind='candidate_validation',
                condition='Await matching validation',bundle_sha=bundle)
    # A first failure leaves a wait which can later receive a successful result.
    await _record_validation(kernel, tid, False)
    sim.script('supervisor:evaluate', wait, wait)
    await sim.step()
    item = await sim.item('p1',tid)
    item['content']['questions'] = [{'id':'receipt_run','text':'Legacy receipt', 'required':True}]
    item['content']['receipt_requirement'].pop('basis',None)
    async with kernel.db.tx() as c:
        await cards.replace_task_item(c,'p1',tid,item)
    return tid, item


async def _record_validation(kernel, tid, passed):
    from psycopg.types.json import Jsonb
    from assistant_kernel.core.db import one
    async with kernel.db.tx() as c:
        row = await one(c, """INSERT INTO core.runs(project_id,task_id,run_type,status,ended_at,input,result,base)
            SELECT 'p1',task_id,'validation','succeeded',clock_timestamp(),%s,%s,base FROM core.runs
            WHERE task_id=%s AND run_type='validation' ORDER BY created_at LIMIT 1 RETURNING run_id""",
            (Jsonb({'bundle_sha':'a'*64}), Jsonb({'passed':passed}), tid))
    return str(row['run_id'])


async def test_old_success_after_newer_failure_cannot_consume_wait(kernel, sim):
    tid,item = await _park_old_validation(kernel,sim)
    first = await _record_validation(kernel,tid,True)
    await _record_validation(kernel,tid,False)
    with pytest.raises(ValueError,match='passing validation run'):
        await kernel.act('p1',item['item_id'],'submit',{'answers':{'receipt_run':first}})
    assert await sim.item('p1',tid)==item
    assert await kernel.claim('none') is None
    await sim.assert_consistent()


async def test_parked_validation_recovers_once_without_owner_submit(kernel, kernel_settings, sim):
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    tid,item = await _park_old_validation(kernel,sim)
    await _record_validation(kernel,tid,False)
    assert await _sync_internal_receipts(kernel,kernel_settings)==0
    assert await sim.item('p1',tid)==item
    passed = await _record_validation(kernel,tid,True)
    assert await _sync_internal_receipts(kernel,kernel_settings)==1
    run=await sim.step()
    assert run['input']['reason']=='validation_passed' and run['input']['validation_run_id']==passed
    assert await _sync_internal_receipts(kernel,kernel_settings)==0
    current=await sim.item('p1',tid)
    with pytest.raises(ValueError,match='passing validation run'):
        await kernel.act('p1',current['item_id'],'submit',{'answers':{'receipt_run':passed}})
    assert not await kernel.claim('never-repeat')
    await sim.assert_consistent()


@pytest.mark.parametrize("image_first", [True, False])
async def test_receipt_text_and_real_image_are_distinct(kernel, kernel_settings, sim, image_first):
    from .test_image_input import stored
    tid = (await kernel.receive("p1", role="pm", text="Resume after a technical receipt"))["task_id"]
    wait = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await remaining material")
    sim.script("supervisor:evaluate", wait, wait, wait, wait)
    await sim.step()
    red = stored(kernel_settings, "red")
    blue = stored(kernel_settings, "blue")
    payloads = [("", [red]), ("images:" + red["sha256"], [])]
    if not image_first:
        payloads.reverse()
    for text, refs in payloads + [("", [red, blue])]:
        await kernel.receive("p1",role="pm",text=text,images=refs)
        assert (await sim.step())["input"]["reason"] == "dependency_update"
    item = await sim.item("p1", tid)
    for text, refs in payloads + [("", [blue, red, red])]:
        await kernel.receive("p1",role="pm",text=text,images=refs)
        assert await kernel.claim("no-repeat") is None
        assert await sim.item("p1",tid) == item
    await sim.assert_consistent()


async def test_preupgrade_form_consumed_before_restart_is_not_reused(kernel, kernel_settings, sim):
    from assistant_kernel.core.db import event
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    tid, item = await _park_old_validation(kernel, sim)
    receipt = await _record_validation(kernel, tid, True)
    async with kernel.db.tx() as c:
        await event(c, "p1", "card_action", task_id=tid, action="submit",
                    item_id="before-upgrade", answers={"receipt_run": receipt})
    assert await _sync_internal_receipts(kernel, kernel_settings) == 0
    with pytest.raises(ValueError, match="passing validation run"):
        await kernel.act("p1", item["item_id"], "submit", {"answers":{"receipt_run":receipt}})
    assert await sim.item("p1", tid) == item
    assert await kernel.claim("nothing") is None
    await sim.assert_consistent()


@pytest.mark.parametrize("case", ["revision", "inactive", "obsolete"])
async def test_stale_wait_cannot_consume_current_validation(kernel, kernel_settings, sim, case):
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    tid, item = await _park_old_validation(kernel, sim)
    receipt = await _record_validation(kernel, tid, True)
    async with kernel.db.tx() as c:
        if case=="revision":
            await machine._update(c, await sim.task(tid), documents={
                **(await sim.task(tid))["documents"],"task_contract":{"sha256":"c"*64}})
        elif case=="inactive":
            await c.execute("UPDATE core.project_lifecycle SET lifecycle_state='archived' WHERE project_id='p1'")
        else:
            item["content"]["receipt_requirement"]["basis"]={"task_contract":"old","solution_design":None}
            await cards.replace_task_item(c,"p1",tid,item)
    assert await _sync_internal_receipts(kernel,kernel_settings)==0
    with pytest.raises(ValueError,match="passing validation run"):
        await kernel.act("p1",item["item_id"],"submit",{"answers":{"receipt_run":receipt}})
    assert await sim.item("p1",tid)==item
    assert await kernel.claim("no-extra") is None


async def test_old_candidate_submit_and_recovery_share_single_consumption(kernel, kernel_settings, sim):
    import asyncio
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    from assistant_kernel.core.kernel import Kernel
    tid, item = await _park_old_validation(kernel, sim)
    receipt = await _record_validation(kernel, tid, True)
    async def submit():
        try:
            await kernel.act("p1", item["item_id"], "submit", {"answers":{"receipt_run":receipt}})
        except cards.StaleItem:
            return 0
        return 1
    assert sum(await asyncio.gather(submit(),_sync_internal_receipts(kernel,kernel_settings)))==1
    called=await sim.step()
    assert called["input"]["reason"] in ("answers","validation_passed")
    restarted = Kernel(kernel_settings, retry_backoff_seconds=0, triage=False)
    assert await _sync_internal_receipts(restarted,kernel_settings)==0
    assert await restarted.claim("no-extra") is None
    await sim.assert_consistent()


@pytest.mark.parametrize("mode", ["same_name", "later_notes", "approval_withdrawn"])
async def test_legacy_wait_bound_to_actual_approved_document_events(kernel, kernel_settings, sim, mode):
    from assistant_kernel.core.db import event
    from assistant_kernel.core import rules
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    from .test_scenarios import start_task, to_build
    from .sim import pm, report
    tid = await start_task(kernel, sim)
    await to_build(kernel, sim, tid)
    sim.script("pm_turn", pm("ready_for_validation", report=report("implementation_report","i1",bundle_sha="b1")))
    await sim.step()
    sim.script("validation", {"passed": True})
    run = await sim.step()
    sim.script("supervisor:evaluate", dict(decision="wait_for_receipt", receipt_kind="internal",condition="prepare legacy fixture"))
    await sim.step()
    original = await sim.task(tid)
    current = await sim.item("p1",tid)
    current["content"]["receipt_requirement"]={"kind":"candidate_validation","bundle_sha":"b1"}
    current["content"]["questions"]=[{"id":"receipt_run","text":"Historic","required":True}]
    async with kernel.db.tx() as c:
        if mode == "same_name":
            await event(c,"p1","card_item_shown",task_id=tid,item_id="ordinary",content={"questions":[{"id":"receipt_run"}]})
            await event(c,"p1","card_action",task_id=tid,action="submit",item_id="ordinary",answers={"receipt_run":str(run["run_id"])})
        await cards.replace_task_item(c,"p1",tid,current)
    async with kernel.db.tx() as c:
        if mode=="approval_withdrawn":
            await machine._update(c, original, approvals={"requirements":original["approvals"]["requirements"]})
        elif mode=="later_notes":
            await machine._update(c, original, documents={**original["documents"],"working_notes":{"sha256":"other"}})
    expected = int(mode!="approval_withdrawn")
    assert await _sync_internal_receipts(kernel,kernel_settings)==expected
    if expected:
        job=await kernel.claim("verify-same-scope")
        assert job["input"]["reason"]=="validation_passed"
        assert rules.approval_valid(await sim.task(tid),"design")
    else:
        assert await sim.item("p1",tid)==current
    await sim.assert_consistent()


@pytest.mark.parametrize("case", ["missing_report", "missing_display", "missing_base", "tied",
                                  "superseded", "missing_answers", "disabled", "retired"])
async def test_ambiguous_history_or_lost_authority_stays_parked(kernel, kernel_settings, sim, project_files, case):
    from assistant_kernel.core.db import event
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    from psycopg.types.json import Jsonb

    tid, item = await _park_old_validation(kernel, sim)
    receipt = await _record_validation(kernel, tid, True)
    original = await sim.task(tid)
    async with kernel.db.tx() as c:
        if case == "missing_report":
            await c.execute("UPDATE core.tasks SET documents=documents #- '{implementation_report,sha256}' "
                            "WHERE task_id=%s", (tid,))
        elif case == "missing_display":
            await c.execute("DELETE FROM core.task_events WHERE task_id=%s AND kind='card_item_shown' "
                            "AND payload->>'item_id'=%s", (tid, item["item_id"]))
        elif case == "missing_base":
            await c.execute("UPDATE core.runs SET base='{}' WHERE run_id=%s", (receipt,))
        elif case == "tied":
            await c.execute("""INSERT INTO core.runs(project_id,task_id,run_type,status,created_at,ended_at,input,result,base)
                SELECT project_id,task_id,run_type,status,created_at,ended_at,input,'{"passed":false}',base
                FROM core.runs WHERE run_id=%s""", (receipt,))
        elif case == "superseded":
            # A different revision intervened, although the current candidate and documents match again.
            for offset, sha in enumerate(("i2", "i1")):
                result = {"report": {"kind": "implementation_report", "sha256": sha, "bundle_sha": "a"*64}}
                await c.execute("""INSERT INTO core.runs(project_id,task_id,run_type,status,ended_at,result,base)
                    VALUES ('p1',%s,'pm_turn','succeeded',now(),%s,%s)""",
                    (tid, Jsonb(result), Jsonb({"state_revision": original["state_revision"] + offset})))
        elif case == "missing_answers":
            await event(c, "p1", "card_item_shown", task_id=tid, item_id="prior", content=item["content"])
            await event(c, "p1", "card_action", task_id=tid, item_id="prior", action="submit",
                        answers={"receipt_run": receipt})
            await cards.replace_task_item(c, "p1", tid, item)
        elif case == "disabled":
            path = project_files / "agents/supervisor/config.yaml"
            path.write_text(path.read_text().replace("status: active", "status: disabled"))
        elif case == "retired":
            await c.execute("INSERT INTO core.pilot_threads(project_id,shared_scope,public_background) "
                            "VALUES ('p1','shared','test')")
            await c.execute("INSERT INTO core.pilot_roles(project_id,role_id,config_sha256,active) "
                            "VALUES ('p1','pm',%s,false)", ("a"*64,))
    assert await _sync_internal_receipts(kernel, kernel_settings) == 0
    with pytest.raises(ValueError, match="passing validation run"):
        await kernel.act("p1", item["item_id"], "submit", {"answers": {"receipt_run": receipt}})
    if case == "retired":
        await kernel.receive("p1", role="pm", text="New evidence")
    assert not await kernel.claim("no-extra")
    assert await sim.item("p1", tid) == item
    assert (await sim.task(tid))["approvals"] == original["approvals"]
    await sim.assert_consistent()


async def test_legacy_modal_rollback_then_valid_submit_with_independent_decisions(kernel, sim):
    from .test_gateway import FakeTransport, GatewayConfig, GatewayService, ProjectChannels, PM_CH, SUP_CH, USER
    from assistant_kernel.core.db import all_rows

    tid, item = await _park_old_validation(kernel, sim)
    receipt = await _record_validation(kernel, tid, True)
    before = await sim.task(tid)
    config = GatewayConfig(guild_id="g", allowed_user_ids=frozenset({USER}),
                           projects={"p1": ProjectChannels("p1", PM_CH, SUP_CH)})
    gateway = GatewayService(kernel, config, FakeTransport())
    other = (await kernel.receive("p2", role="pm", text="Separate work"))["task_id"]
    from .sim import next_step
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.drain()
    other_item = await sim.item("p2", other)
    assert other_item
    for action in ("reject", "approve"):
        async with kernel.db.tx() as c:
            await cards.add_item(c, "p1", cards.new_item(
                target_kind="consultation", target_id=action, kind="decision", origin="supervisor",
                content={"decision": "new_task", "message": "Separate work", "data": {"goal": action},
                         "actions": ["approve", "reject"]}))
        await gateway.sync_cards()
        button = next(b for b in gateway.transport.last_card()["buttons"] if b["label"] ==
                      {"reject": "Decline", "approve": "Approve"}[action])
        await gateway.on_button(channel_id=SUP_CH, user_id=USER, interaction_id=action, custom_id=button["custom_id"])
        assert not cards.actionable(await kernel.card("p1"))
        assert await sim.item("p1", tid) == item
    for click, value in [("wrong", "old"), ("current", receipt)]:
        reply = await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id=click,
                                       custom_id=f"core:{item['item_id']}:answer:0", values={"receipt_run": value})
        if click == "wrong":
            assert "passing validation run" in reply.text
            assert await sim.item("p1", tid) == item and not await kernel.claim("no-resume")
    resumed = await kernel.claim("verify")
    assert resumed["input"]["reason"] == "answers" and resumed["input"]["answers"]["receipt_run"] == receipt
    assert str(resumed["task_id"]) == str(tid)
    assert await sim.item("p2", other) == other_item
    assert (await sim.task(tid))["approvals"] == before["approvals"]
    async with kernel.db.tx() as c:
        events = await all_rows(c, """SELECT kind,payload FROM core.task_events WHERE task_id=%s
            AND kind IN ('card_action','validation_reused') ORDER BY event_id""", (tid,))
        assert [e["kind"] for e in events[-2:]] == ["card_action", "validation_reused"]
        assert [e["payload"]["answers"]["receipt_run"] for e in events
                if e["payload"].get("action") == "submit"] == [receipt]
    await sim.assert_consistent()


@pytest.mark.parametrize("kind", ["internal", "external", "candidate_validation"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_wait_stays_silent_after_restart_and_expiry(kernel, kernel_settings, sim, kind, legacy):
    from datetime import datetime, timedelta
    from assistant_kernel.core.db import one
    from assistant_kernel.core.kernel import Kernel
    from .test_gateway import FakeTransport, GatewayConfig, GatewayService, ProjectChannels, PM_CH, SUP_CH, USER

    tid = (await kernel.receive("p1", role="pm", text="Check current material"))["task_id"]
    wait = dict(decision="wait_for_receipt", receipt_kind=kind, condition="Await verified evidence")
    if kind == "candidate_validation":
        from psycopg.types.json import Jsonb
        wait["bundle_sha"] = "b1"
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.tasks SET documents=%s WHERE task_id=%s",
                            (Jsonb({"implementation_report": {"bundle_sha": "b1", "sha256": "i1"}}), tid))
    sim.script("supervisor:evaluate", wait)
    await sim.step()
    item = await sim.item("p1", tid)
    if legacy:
        item["content"]["questions"] = [{"id": "receipt_run", "text": "Old form"}]
        if kind == "candidate_validation":
            item["content"]["receipt_requirement"].pop("basis")
        async with kernel.db.tx() as c:
            await cards.replace_task_item(c, "p1", tid, item)
    cfg = GatewayConfig(guild_id="g", allowed_user_ids=frozenset({USER}),
                        projects={"p1": ProjectChannels("p1", PM_CH, SUP_CH)})
    transport = FakeTransport()
    for owner in (kernel, Kernel(kernel_settings, triage=False)):
        gateway = GatewayService(owner, cfg, transport)
        await gateway.sync_cards()
        for hours in (1, 24, 25, 169):
            await gateway.remind(datetime.fromisoformat(item["created_at"]) + timedelta(hours=hours))
        assert not transport.messages and not cards.actionable(await owner.card("p1"))
        assert "No open cards" in await gateway.pending_text(SUP_CH)
        assert "Open cards: 0" in await gateway.status_text(PM_CH)
    async with kernel.db.tx() as c:
        await c.execute("UPDATE core.tasks SET updated_at=now()-interval '8 days' WHERE task_id=%s", (tid,))
        await c.execute("UPDATE core.messages SET created_at=now()-interval '8 days' WHERE task_id=%s", (tid,))
    assert await kernel.expire_idle_tasks() == await kernel.expire_idle_tasks() == []
    async with kernel.db.tx() as c:
        assert await one(c, "SELECT count(*) AS n FROM core.task_events WHERE task_id=%s "
                            "AND kind='internal_wait_due'", (tid,)) == {"n": 1}
    assert await sim.item("p1", tid) == item
    assert not await kernel.claim("no-extra")
    await kernel.cancel_task(tid)
    assert (await sim.task(tid))["state"] == "cancelled"
    await sim.assert_consistent()


@pytest.mark.parametrize("entry", ["direct", "triage", "reroute", "handoff"])
@pytest.mark.parametrize("blocked", ["disabled", "basis", "candidate"])
async def test_pm_receipt_rechecks_supervisor_before_consumption(kernel, sim, project_files, entry, blocked):
    from psycopg.types.json import Jsonb
    from .sim import next_step

    side = (await kernel.receive("p2", role="pm", text="Independent task"))["task_id"]
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.step()
    other = await sim.item("p2", side)
    if entry == "reroute":
        kernel.triage = True
        await kernel.receive("p1", role="pm", text="New receipt")
        kernel.triage = False
    tid = (await kernel.receive("p1", role="pm", text="Check the handoff"))["task_id"]
    wait = dict(decision="wait_for_receipt", receipt_kind="external", condition="Pending")
    sim.script("supervisor:evaluate", wait)
    review = await kernel.claim("initial", run_types=("supervisor",))
    await kernel.complete(review, wait)
    before = await sim.item("p1", tid)
    approvals = (await sim.task(tid))["approvals"]
    assert before and cards.dependency(before)
    if entry == "triage":
        kernel.triage = True
        async with kernel.db.tx() as c:
            await c.execute("""UPDATE core.projects SET settings=settings || '{"operation_execution":true}'
                               WHERE project_id='p1'""")
    if entry == "handoff":
        await kernel.ensure_project("p3")
        source = project_files.parent / "p3"
        source.mkdir(exist_ok=True)
        (source / "project.yaml").write_text("project_id: p3\ncapabilities: [routing]\n", "utf-8")
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.projects SET kind='chief_of_staff' WHERE project_id='p3'")

    async def send():
        if entry == "handoff":
            await kernel.receive("p3", role="supervisor", text="Forward the result", user_id="u1")
            run = await kernel.claim("router", run_types=("supervisor",))
            await kernel.complete(run, {"decision": "route", "reply": "Send the result?",
                "_capabilities": ["routing"], "route": {"project_id": "p1", "target_role": "pm",
                "reason": "Original task", "handoff": "New receipt"}})
            item = next(i for i in (await kernel.card("p3"))["items"] if i["content"]["decision"] == "handoff")
            await kernel.act("p3", item["item_id"], "approve", user_id="u1")
        elif entry == "reroute" and (run := await kernel.claim("worker", run_types=("triage",))):
            await kernel.complete(run, {"decision": "start_task", "goal": "New receipt"})
        else:
            await kernel.receive("p1", role="pm", text="New receipt")
            if entry == "triage":
                run = await kernel.claim("worker", run_types=("triage",))
                await kernel.complete(run, {"decision": "supplement"})

    path = project_files / "agents/supervisor/config.yaml"
    active = path.read_text("utf-8")
    docs = (await sim.task(tid))["documents"]
    if blocked == "disabled":
        path.write_text(active.replace("status: active", "status: disabled"), "utf-8")
    else:
        change = {"task_contract": {"sha256": "new"}} if blocked == "basis" else {
            "implementation_report": {"bundle_sha": "git:new"}}
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.tasks SET documents=documents || %s WHERE task_id=%s", (Jsonb(change), tid))
        with pytest.raises(cards.StaleItem):
            await kernel.act("p1", before["item_id"], "revise", {"text": "Old evidence"})
    await send()
    assert await sim.item("p1", tid) == before and await kernel.claim("blocked") is None
    async with kernel.db.tx() as c:
        assert not await machine.one(c, "SELECT 1 FROM core.task_events WHERE task_id=%s AND kind='internal_evidence'", (tid,))
        await c.execute("UPDATE core.tasks SET documents=%s WHERE task_id=%s", (Jsonb(docs), tid))
    path.write_text(active, "utf-8")
    await send()
    run = await sim.step()
    assert run["input"]["reason"] == "dependency_update" and str(run["task_id"]) == str(tid)
    parked = await sim.item("p1", tid)
    await send()
    assert await sim.item("p1", tid) == parked and await kernel.claim("duplicate") is None
    assert (await sim.task(tid))["approvals"] == approvals
    assert await sim.item("p2", side) == other
    await sim.assert_consistent()


@pytest.mark.parametrize("kind", ["internal", "external", "candidate_validation"])
@pytest.mark.parametrize("length", [5, 901])
async def test_status_shows_recovery_before_progress(kernel, sim, kind, length):
    from assistant_kernel.core.gateway import render
    from assistant_kernel.core.gateway.service import GatewayService
    from .test_gateway import FakeTransport, GatewayConfig, ProjectChannels, PM_CH, SUP_CH, USER

    bundle = "a" * 64
    if kind == "candidate_validation":
        tid, _ = await _approved_candidate(kernel, sim, bundle)
        await _record_validation(kernel, tid, False)
    else:
        tid = (await kernel.receive("p1", role="pm", text="Check"))["task_id"]
    wait = dict(decision="wait_for_receipt", receipt_kind=kind, condition="Recover when C-901 arrives",
                message="a" * length, bundle_sha=bundle)
    sim.script("supervisor:evaluate", wait)
    await sim.step()
    item = await sim.item("p1", tid)
    assert not render.render_item(item)["buttons"]
    config = GatewayConfig(guild_id="g", allowed_user_ids=frozenset({USER}),
                           projects={"p1": ProjectChannels("p1", PM_CH, SUP_CH)})
    gateway = GatewayService(kernel, config, FakeTransport())
    status = await gateway.status_text(SUP_CH)
    assert wait["condition"] in status and "Open cards: 0" in status
    if length == 5:
        assert wait["message"] in status
    async with kernel.db.tx() as c:
        await cards.add_item(c, "p1", cards.new_item(target_kind="consultation", target_id="proposal",
            kind="decision", origin="supervisor", content={"decision": "new_task", "message": "Plan",
                                                          "actions": ["approve", "reject"]}))
    assert "Open cards: 1" in await gateway.status_text(SUP_CH)
    assert len(cards.actionable(await kernel.card("p1"))) == 1


@pytest.mark.parametrize("action", ["submit", "revise", "stop", "omitted", "conflict", "invalid"])
async def test_mixed_relay_keeps_internal_work_off_form(kernel, sim, action):
    from .test_scenarios import start_task, execute_next
    from .sim import pm

    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    original = [dict(id="log", text="Check the log", handoff="internal"),
                dict(id="region", text="Choose region", handoff="user")]
    routes = [dict(covers=["log"], route="internal", producer="Maintainer",
                   receipt_kind="internal", condition="Collect logs")]
    questions = [dict(id="area", text="Choose a region", covers=["region"], handoff="user")]
    if action == "omitted":
        original.append(dict(id="scope", text="Choose scope", handoff="user"))
    if action == "conflict":
        questions.append(dict(id="wrong", text="Wrong", covers=["region"]))
    if action == "invalid":
        questions.append(dict(id="wrong", text="Unknown", covers=["unknown"]))
    sim.script("pm_turn", pm("needs_input", questions=original))
    sim.script("supervisor:evaluate", dict(decision="relay_pm_questions", question_routes=routes, questions=questions,
               suggested={"log": {"answer": "internal"}, "scope": {"answer": "all"}}))
    await sim.step()
    await sim.step()
    if action in ("omitted", "conflict", "invalid"):
        assert not await sim.item("p1", tid)
        retry = await kernel.claim("retry")
        assert retry["error"]["type"] == "invalid_result"
        assert {"omitted": "scope", "conflict": "region", "invalid": "unknown"}[action] in retry["error"]["message"]
        questions = questions[:1]
        if action == "omitted":
            questions.append(dict(id="scope", text="Choose scope", covers=["scope"]))
        await kernel.complete(retry, dict(decision="relay_pm_questions", question_routes=routes, questions=questions))
    item = await sim.item("p1", tid)
    content = item["content"]
    shown = [q["id"] for q in content["questions"]]
    assert shown == ["area"] + (["scope"] if action == "omitted" else [])
    assert "log" not in content["suggested"]
    assert content["pm_questions"][0]["handoff"] == "internal"
    if action in ("submit", "omitted"):
        with pytest.raises(ValueError):
            await kernel.act("p1", item["item_id"], "submit", {"answers": {} if action == "submit" else {"area": "Paris"}})
        answers = {key: "Paris" for key in shown}
        await kernel.act("p1", item["item_id"], "submit", {"answers": answers})
        run = await kernel.claim("pm")
        assert run["input"]["answers"] == answers and run["input"]["pm_questions"][0]["handoff"] == "internal"
    elif action in ("revise", "stop"):
        await kernel.act("p1", item["item_id"], action, {"text": "Correction"} if action == "revise" else {})
        if action == "stop":
            assert (await sim.task(tid))["state"] == "cancelled"
        else:
            assert (await kernel.claim("next"))["input"]["reason"] == "revise"
    await sim.assert_consistent()


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("route", ["automatic", "race", "retry", "retry-stale", "retry-revoked",
                                  "retry-legacy", "retry-legacy-missing", "retry-legacy-ambiguous"])
async def test_current_validation_from_actual_build(kernel, sim, project_files, kernel_settings, saved, route):
    import asyncio
    from assistant_kernel.core.kernel import Kernel
    from assistant_kernel.core.vault_sync import _sync_internal_receipts
    from .sim import pm, report
    from .test_scenarios import start_task, to_build, execute_next

    tid = await start_task(kernel, sim)
    await to_build(kernel, sim, tid)
    bundle = "a" * 64
    doc = report("implementation_report", "i1", bundle_sha=bundle)
    if saved:
        sim.script("pm_turn", pm("completed", report=doc))
        await execute_next(kernel, sim, tid, "build")
    sim.script("pm_turn", pm("ready_for_validation", **({} if saved else {"report": doc})))
    submit = await sim.step()
    if route.startswith("retry"):
        failed = await kernel.claim("validation")
        for attempt in range(failed["max_attempts"]):
            if attempt:
                failed = await kernel.claim("validation")
            await kernel.fail(failed, {"message": "Execution failed"})
        decision = await sim.item("p1", tid)
        assert decision["content"]["decision"] == "run_failed"
        if route.startswith("retry-legacy"):
            # Reproduce the post1 transaction: the run and the displayed item
            # share a timestamp, but neither carries a submission or failure ID.
            from psycopg.types.json import Jsonb
            data = decision["content"]["data"]
            data.pop("failed_run")
            data["run_input"].pop("submission")
            async with kernel.db.tx() as c:
                await c.execute("UPDATE core.runs SET input=%s WHERE run_id=%s",
                                (Jsonb(data["run_input"]), failed["run_id"]))
                await c.execute("UPDATE core.interactions SET items=%s WHERE project_id='p1' AND status='open'",
                                (Jsonb([decision]),))
                await c.execute("""UPDATE core.task_events SET payload=jsonb_set(payload,'{content,data}',%s)
                    WHERE task_id=%s AND payload->>'item_id'=%s""", (Jsonb(data), tid, decision["item_id"]))
                if route == "retry-legacy-missing":
                    await c.execute("DELETE FROM core.task_events WHERE task_id=%s AND payload->>'item_id'=%s",
                                    (tid, decision["item_id"]))
                elif route == "retry-legacy-ambiguous":
                    await c.execute("""INSERT INTO core.runs(project_id,task_id,run_type,status,base,input,created_at,ended_at)
                        SELECT project_id,task_id,run_type,status,base,input,created_at,ended_at
                        FROM core.runs WHERE run_id=%s""", (failed["run_id"],))
        await kernel.act("p1", decision["item_id"], "retry")
    sim.script("validation", {"passed": True})
    verified = await sim.step()
    receipt = str(verified["run_id"])
    if route.startswith("retry-legacy"):
        assert "submission" not in verified["input"]
        assert verified["input"]["retry_origin"] == (str(failed["run_id"]) if route == "retry-legacy" else None)
    else:
        assert verified["input"]["submission"]["pm_run"] == str(submit["run_id"])
        assert verified["input"]["submission"]["report"] == doc["sha256"]
    if route.startswith("retry") and not route.startswith("retry-legacy"):
        assert verified["input"]["submission"] == failed["input"]["submission"]
        assert verified["input"]["retry_origin"] == str(failed["run_id"])
    approvals = (await sim.task(tid))["approvals"]
    wait = dict(decision="wait_for_receipt", receipt_kind="candidate_validation", condition="Pending", bundle_sha=bundle)
    path = project_files / "agents/supervisor/config.yaml"
    active = path.read_text()
    if route != "automatic":
        path.write_text(active.replace("status: active", "status: disabled"))
    sim.script("supervisor:evaluate", wait)
    assert (await sim.step())["input"]["reason"] == "validation_passed"
    if route != "automatic":
        item = await sim.item("p1", tid)
        item["content"]["questions"] = [dict(id="receipt_run", text="Legacy", required=True)]
        item["content"]["receipt_requirement"].pop("basis")
        async with kernel.db.tx() as c:
            await cards.replace_task_item(c, "p1", tid, item)
        assert not await _sync_internal_receipts(kernel, kernel_settings)
        path.write_text(active)
        if route.startswith("retry"):
            with pytest.raises(ValueError):
                await kernel.act("p1", item["item_id"], "submit", {"answers": {"receipt_run": str(failed["run_id"])}})
            assert await sim.item("p1", tid) == item
        if route in ("retry-stale", "retry-revoked", "retry-legacy-missing", "retry-legacy-ambiguous"):
            async with kernel.db.tx() as c:
                if route == "retry-stale":
                    await c.execute("""UPDATE core.tasks SET documents=jsonb_set(documents,
                        '{implementation_report,sha256}', '"changed"') WHERE task_id=%s""", (tid,))
                elif route == "retry-revoked":
                    await c.execute("UPDATE core.projects SET status='archived' WHERE project_id='p1'")
            assert not await _sync_internal_receipts(kernel, kernel_settings)
            with pytest.raises(ValueError):
                await kernel.act("p1", item["item_id"], "submit", {"answers": {"receipt_run": receipt}})
            assert item == await sim.item("p1", tid) and not await kernel.claim("blocked")
            return

        async def submit_form():
            try:
                await kernel.act("p1", item["item_id"], "submit", {"answers": {"receipt_run": receipt}})
            except cards.StaleItem:
                return 0
            return 1

        assert sum(await asyncio.gather(submit_form(), _sync_internal_receipts(kernel, kernel_settings))) == 1
    run = await kernel.claim("verify")
    assert run["input"]["reason"] in ("validation_passed", "answers")
    if run["input"]["reason"] == "answers":
        assert run["input"]["answers"]["receipt_run"] == receipt
    else:
        assert run["input"]["validation_run_id"] == receipt
    await kernel.complete(run, wait)
    parked = await sim.item("p1", tid)
    restarted = Kernel(kernel_settings, triage=False)
    assert not await _sync_internal_receipts(restarted, kernel_settings)
    assert not await restarted.claim("repeat")
    assert parked == await sim.item("p1", tid) and approvals == (await sim.task(tid))["approvals"]
    await sim.assert_consistent()


@pytest.mark.parametrize("case", ["same-text", "same-image", "changed-text", "changed-image",
                                  "new-then-duplicate", "two-new", "same-after-triage", "disabled"])
async def test_inflight_receipt_rechecks_actual_inputs(kernel, sim, kernel_settings, project_files, case):
    from assistant_kernel.core.images import select_images
    from .sim import next_step
    from .test_image_input import stored

    side = (await kernel.receive("p2", role="pm", text="Other"))["task_id"]
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.step()
    other = await sim.item("p2", side)
    tid = (await kernel.receive("p1", role="pm", text="Verify"))["task_id"]
    wait = dict(decision="wait_for_receipt", condition="Pending", receipt_kind="internal")
    sim.script("supervisor:evaluate", wait, wait, wait)
    await sim.step()
    approvals = (await sim.task(tid))["approvals"]
    original = await sim.item("p1", tid)
    if case == "same-after-triage":
        kernel.triage = True
        async with kernel.db.tx() as c:
            await c.execute("""UPDATE core.projects SET settings=settings || '{"operation_execution":true}'
                               WHERE project_id='p1'""")

    async def deliver(event, text, images):
        result = await kernel.receive("p1", role="pm", text=text, images=images, channel="pm",
                                      external_event_id=event)
        if result["action"] == "triage":
            run = await kernel.claim("triage", run_types=("triage",))
            await kernel.complete(run, dict(decision="supplement"))

    photos = [stored(kernel_settings)] if "image" in case else []
    await deliver("first", "Plain text", photos)
    first = await kernel.claim("verify")
    assert first["input"]["reason"] == "dependency_update"
    assert first["input"]["receipt_key"] and first["input"]["receipt_requirement"]["kind"] == "internal"
    assert first["input"]["wait_since"] == original["created_at"]
    if case in ("new-then-duplicate", "two-new"):
        await deliver("new", "New text", [])
    if case == "disabled":
        path = project_files / "agents/supervisor/config.yaml"
        path.write_text(path.read_text().replace("status: active", "status: disabled"))
    blue = stored(kernel_settings, "blue") if case == "changed-image" else None
    await deliver("second", "Changed" if case in ("changed-text", "two-new", "disabled") else "Plain text",
                  [blue] if blue else photos)
    await deliver("repeat", " Plain   text ", photos)
    await kernel.complete(first, wait)
    follow = await sim.step()
    expected = {"changed-text": "Changed", "changed-image": "Plain text", "new-then-duplicate": "New text",
                "two-new": "New text\nChanged"}.get(case)
    assert bool(follow) == bool(expected)
    if follow:
        assert follow["input"]["reason"] == "dependency_update" and follow["input"]["text"] == expected
        assert len(follow["input"]["receipt_keys"]) == (2 if case == "two-new" else 1)
        source = await kernel.get_message(follow["input"]["message_id"])
        assert source["body"]["text"] == expected.splitlines()[-1]
        if blue:
            selected, _, _ = select_images(await kernel.image_inputs(follow))
            assert blue["sha256"] in {ref["sha256"] for ref in selected}
        await deliver("repeat-new", source["body"]["text"], source["body"].get("images") or [])
    assert not await kernel.claim("duplicate")
    parked = await sim.item("p1", tid)
    assert parked["item_id"] != original["item_id"] and cards.internal_wait(parked)
    assert parked["content"]["message"] == wait["condition"]
    assert parked["content"]["receipt_requirement"] == original["content"]["receipt_requirement"]
    assert parked["content"]["wait_since"] == original["created_at"]
    assert not parked["content"]["questions"] and not cards.actionable(await kernel.card("p1"))
    async with kernel.db.tx() as c:
        runs = await machine.all_rows(c, """SELECT status, input FROM core.runs
            WHERE task_id=%s AND run_type='supervisor' AND input->>'reason'='dependency_update'""", (tid,))
    assert len(runs) == 1 + int(bool(expected))
    assert all(r["status"] == "succeeded" for r in runs)
    assert (await sim.task(tid))["approvals"] == approvals and await sim.item("p2", side) == other
    await sim.assert_consistent()


@pytest.mark.parametrize("text_first", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_manifest_and_description_have_separate_receipts(kernel, sim, kernel_settings, text_first, legacy):
    import hashlib
    from assistant_kernel.core.kernel import Kernel
    from assistant_kernel.core.vault_sync import _sync_internal_receipts

    tid = (await kernel.receive("p1", role="pm", text="Check handoff"))["task_id"]
    work = kernel_settings.data_root / "vaults/p1/runs" / str(tid) / "work"
    path = work / "first/SHA256SUMS.txt"
    path.parent.mkdir(parents=True)
    raw = b"a" * 64 + b"  proof.txt\n"
    digest = hashlib.sha256(raw).hexdigest()
    caption = "manifest " + digest
    wait = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await result",
                receipt_manifest="workspace://run_work/first/SHA256SUMS.txt")
    moved = dict(wait, condition="New description", receipt_manifest="workspace://run_work/next/SHA256SUMS.txt")
    sim.script("supervisor:evaluate", wait, wait, moved)
    await sim.step()

    async def deliver(text, event):
        if text:
            await kernel.receive("p1", role="pm", text=caption, channel="pm", external_event_id=event)
        else:
            temp = path.with_suffix(".tmp")
            temp.write_bytes(raw)
            temp.replace(path)
            await _sync_internal_receipts(kernel, kernel_settings)
        return await sim.step()

    first = await deliver(text_first, "first")
    assert first["input"]["reason"] == "dependency_update"
    if legacy:
        # Reproduce the old untyped event while retaining the actual original enqueue and message.
        basis = str(sorted(first["input"]["receipt_requirement"]["basis"].items()))
        key = hashlib.sha256((caption + basis).encode()).hexdigest()
        async with kernel.db.tx() as c:
            await c.execute("""UPDATE core.task_events SET payload=jsonb_build_object('key',%s::text)
                               WHERE task_id=%s AND kind='internal_evidence'""", (key, tid))
    second = await deliver(not text_first, "second")
    assert second["input"]["reason"] == "dependency_update"
    producer, user = (second, first) if text_first else (first, second)
    assert producer["input"]["producer_manifest"]["sha256"] == digest and user["input"]["text"] == caption
    path = work / "next/SHA256SUMS.txt"
    path.parent.mkdir()
    path.write_bytes(raw)
    restarted = Kernel(kernel_settings, triage=False)
    for _ in range(2):
        assert not await _sync_internal_receipts(restarted, kernel_settings)
    await restarted.receive("p1", role="pm", text=caption, channel="pm", external_event_id="repeat")
    assert not await restarted.claim("duplicate")
    path.write_bytes(b"b" * 64 + b"  new.txt\n")
    assert await _sync_internal_receipts(restarted, kernel_settings) == 1
    assert (await restarted.claim("new"))["input"]["reason"] == "dependency_update"
    await sim.assert_consistent()


@pytest.mark.parametrize("redraw,classified", [
    ("staff", True), ("staff", False),
    ("staff-resolved", True), ("staff-resolved-mixed", True), ("staff-resolved-stale", True),
    ("staff-optional", True), ("staff-optional", False),
    ("staff-two", True), ("staff-two", False),
    ("staff-two-user", True), ("staff-two-user", False),
    ("staff-two-wait", True), ("staff-two-wait", False),
    ("staff-two-choice", True), ("staff-two-choice", False),
    ("staff-two-name-ask_user", True), ("staff-two-name-ask_user", False),
    ("staff-two-name-relay_pm_questions", True), ("staff-two-name-relay_pm_questions", False),
    ("staff-two-name-omitted-ask_user", True), ("staff-two-name-omitted-ask_user", False),
    ("staff-two-name-omitted-relay_pm_questions", True), ("staff-two-name-omitted-relay_pm_questions", False),
    ("staff-two-name-unmarked-ask_user", True), ("staff-two-name-unmarked-ask_user", False),
    ("staff-two-name-unmarked-relay_pm_questions", True), ("staff-two-name-unmarked-relay_pm_questions", False),
    ("staff-choices", True), ("staff-choices", False),
    (None, True), ("ask_user", False), ("relay_pm_questions", False),
    ("ask_user", True), ("relay_pm_questions", True),
])
async def test_mixed_relay_paged_handover(kernel, sim, kernel_settings, project_files, fake_harness, redraw, classified):
    from assistant_kernel.core.executors.pm import execute_pm
    from assistant_kernel.core.dispatch import ExecutionContext
    from .test_gateway import GatewayService, GatewayConfig, ProjectChannels, FakeTransport, PM_CH, click, SUP_CH, USER
    from .test_scenarios import start_task, execute_next
    from .sim import pm

    config = GatewayConfig(guild_id="g", allowed_user_ids=frozenset({USER}),
                           projects={"p1": ProjectChannels("p1", PM_CH, SUP_CH)})
    gateway = GatewayService(kernel, config, FakeTransport())
    staff = bool(redraw and redraw.startswith("staff"))
    if staff:
        from .test_personnel import enrolled, propose, spec, finish_first_assignment
        from assistant_kernel.core.executors.supervisor import execute_supervisor
        from assistant_kernel.core.executors.job import execute_pilot_turn

        await enrolled(kernel, project_files)
        employee(project_files, "maintainer")
        appointment = await propose(kernel, **spec("hire", "maintainer"))
        await kernel.act("p1", appointment["item_id"], "approve")
        await finish_first_assignment(kernel, appointment)
        # Exercise the standard PM with a team of approved specialists.
        async with kernel.db.tx() as conn:
            await conn.execute("UPDATE core.pilot_threads SET stage_roles=false WHERE project_id='p1'")
    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    original = [dict(id="log", text="Collect logs", handoff="internal"),
                dict(id="region", text="Region", handoff="user")]
    original.extend(dict(id=f"p{i}", text=f"Preference {i}", required=False) for i in range(1, 6))
    assignment = "Build maintainer: delivers proof after validation ends"
    routes = [dict(covers=["log"], route="internal", producer="Build maintainer",
                   receipt_kind="internal", condition="delivers proof after validation ends")]
    questions = [dict(id="area", text="Choose a region", covers=["region"], required=False)]
    questions.extend(dict(q, covers=[q["id"]]) for q in original[2:])
    if staff:
        role = "maintainer" if classified else "unavailable"
        brief = "Deliver logs after validation ends"
        ids = ["log"]
        if redraw.startswith("staff-resolved"):
            original = original[:2 if redraw.endswith("mixed") else 1]
        if redraw == "staff-optional":
            original[0]["required"] = False
        if redraw.startswith("staff-two"):
            original.insert(1, dict(id="trace", text="Check test output", handoff="internal"))
            ids.append("trace")
            brief = "Deliver logs and test output after validation ends"
        if redraw == "staff-two-choice":
            original.insert(2, dict(id="format", text="Format", options=["PDF", "CSV"]))
            original.pop()
        if redraw.startswith("staff-two-name"):
            original.insert(2, dict(id="format", text="Report display name"))
            original.pop()
        if redraw == "staff-choices":
            original.insert(1, dict(id="format", text="Receipt format", handoff="user"))
            original.pop()
        if "unmarked" in redraw:
            for q in original:
                q.pop("handoff", None)
        assignment = f"{role}: {brief}"
        routes = [dict(covers=[key], route="internal", role_id=role) for key in ids]
        user_routes = [dict(covers=[q["id"]], route="user") for q in original if q["id"] not in ids]
    initial = questions if classified else [dict(q, covers=[q["id"]]) for q in original[1:]]

    async def complete_pm(run, result):
        if staff:
            role_id, work_id = kernel.pilot_assignment(run)
            assert (role_id, work_id) == ("pm", str(tid))
            async with kernel.db.tx() as conn:
                profile = await machine.one(conn, """SELECT config_sha256 FROM core.pilot_roles
                    WHERE project_id=%s AND role_id=%s AND active""", (run["project_id"], role_id))
            binding = run["pilot_binding"]
            result["pilot_receipt"] = dict(generation=binding["generation"], native_id=binding["native_id"],
                                           work=result.copy(), **profile)
        await kernel.complete(run, result)

    if staff:
        await complete_pm(await kernel.claim("pm", pilot_worker=True), pm("needs_input", questions=original))
        ctx = ExecutionContext(kernel, {"settings": kernel_settings, "harness": fake_harness,
                                        "pilot_public_root": project_files, "pilot_harness": fake_harness,
                                        "pilot_briefs": {}})
        supervisor = await kernel.claim("control")
        fake_harness.script("supervisor", dict(decision="ask_staff", question_routes=routes + user_routes,
                                                ask_staff=dict(role_id=role, question=brief, covers=ids)))
        result = await execute_supervisor(supervisor, ctx)
        assert "decision=ask_staff" in fake_harness.calls[-1].prompt
        await kernel.complete(supervisor, result)
        await sim.assert_consistent()
        if classified:
            lookup = await kernel.claim("staff", pilot_worker=True, run_types=("role_turn",))
            assert lookup["input"]["shared_question"] == brief + "\nPM question IDs: " + ", ".join(ids)
            assert lookup["input"]["pm_question_ids"] == ids
            assert "pm_questions" not in lookup["input"]
            report = "Verified 14 records" if redraw.startswith("staff-resolved") else "Awaiting validation"
            fake_harness.script("supervisor", dict(outcome="completed", summary=report))
            await kernel.complete(lookup, await execute_pilot_turn(lookup, ctx))
            assert brief in fake_harness.calls[-1].prompt
            assert "Receipt format" not in fake_harness.calls[-1].prompt
            assert "Report display name" not in fake_harness.calls[-1].prompt
        resumed = await kernel.claim("control")
        assert resumed["input"]["consulted_role"]["role_id"] == role
        if redraw.startswith("staff-two"):
            assert resumed["input"]["pm_questions"] == original
            expected = ["log", "trace"]
            assert resumed["input"]["staff_question_ids"] == expected
        assert resumed["input"]["staff_question_ids"] == ids
        if redraw.startswith("staff-resolved"):
            if redraw.endswith("stale"):
                async with kernel.db.tx() as conn:
                    await conn.execute("UPDATE core.pilot_roles SET config_sha256=%s WHERE role_id=%s AND project_id='p1'",
                                       ('c'*64, role))
            answer = dict(decision="ask_user", question_routes=[dict(routes[0], resolved=True)] + user_routes)
            await kernel.complete(resumed, answer)
            if redraw.endswith("stale"):
                retry = await kernel.claim("retry")
                assert retry["run_type"] == "supervisor" and "superseded" in retry["error"]["message"]
                return
            item = await sim.item("p1", tid)
            if user_routes:
                assert [q["id"] for q in item["content"]["questions"]] == ["region"]
                await kernel.act("p1", item["item_id"], "submit", {"answers": {"region":"Paris"}})
            else:
                assert item is None
            run = await kernel.claim("pm", pilot_worker=True)
            assert run["run_type"] == "pm_turn"
            data = run["input"]
            assert data["answers"] == ({"region": "Paris"} if user_routes else {})
            assert data["staff_evidence"] == dict(ids=["log"], report=report, run_id=str(lookup["run_id"]))
            from assistant_kernel.core.executors.pm import render_turn
            prompt = render_turn(await sim.task(tid), data, [])
            assert report in prompt and ("Paris" in prompt) == bool(user_routes)
            await sim.assert_consistent()
            return
        if not classified or "unmarked" in redraw:
            routes = [dict(covers=[key], route="uncertain", recommendation="Skip",
                           explanation="The team can check this later.") for key in ids]
        if redraw in ("staff", "staff-two-wait"):
            decision = "wait_for_receipt"
            result = dict(decision=decision, receipt_kind="internal", condition=brief,
                          question_routes=routes + user_routes)
        else:
            questions = [dict(q, covers=[q["id"]]) for q in original if q["id"] not in ids]
            decision = "ask_user"
            if redraw.startswith("staff-two-name"):
                questions[0]["handoff"] = "user"
                decision = redraw.split("-")[-1]
                if "omitted" in redraw:
                    # A missing display name must be returned for correction.
                    await kernel.complete(resumed, dict(decision=decision, question_routes=routes,
                                                        questions=questions[1:]))
                    assert not await sim.item("p1", tid)
                    resumed = await kernel.claim("retry")
                    assert "format" in resumed["error"]["message"]
            result = dict(decision=decision, questions=questions, question_routes=routes)
        await kernel.complete(resumed, result)
        await sim.assert_consistent()
        previous = await sim.item("p1", tid)
        assert [q["id"] for q in previous["content"]["questions"]] == [
            q["id"] for q in original if not classified or "unmarked" in redraw or q["id"] not in ids]
        if decision != "wait_for_receipt":
            await kernel.receive("p1", role="pm", text="Refresh the choices")
            decision = "ask_user" if classified else "relay_pm_questions"
            if redraw.startswith("staff-two-name"):
                bad = questions + [dict(id="wrong", text="Logs", handoff="user", covers=["log"])]
                sim.script("supervisor:review_input", dict(decision="upgrade",
                    item=dict(decision=decision, questions=bad, question_routes=routes)))
                await sim.step()
                assert await sim.item("p1", tid) == previous
            sim.script("supervisor:review_input", dict(decision="upgrade",
                item=dict(decision=decision, questions=questions, question_routes=routes)))
            await sim.step()
            assert (await sim.item("p1", tid))["item_id"] != previous["item_id"]
        await sim.assert_consistent()
    else:
        sim.script("pm_turn", pm("needs_input", questions=original))
        sim.script("supervisor:evaluate", dict(decision="relay_pm_questions", questions=initial,
                                               question_routes=routes))
        await sim.step()
        await sim.step()
    if redraw and not staff:
        previous = await sim.item("p1", tid)
        await kernel.receive("p1", role="pm", text="Update the choices")
        sim.script("supervisor:review_input", dict(decision="upgrade",
                   item=dict(decision=redraw, questions=questions, question_routes=routes)))
        assert (await sim.step())["purpose"] == "review_input"
        assert (await sim.item("p1", tid))["item_id"] != previous["item_id"]
    item = await sim.item("p1", tid)
    await gateway.sync_cards()
    assert assignment not in gateway.transport.last_card()["text"]
    first = (await click(gateway, "Answer 1-5")).modal
    count = len(item["content"]["questions"])
    last = (await click(gateway, f"Answer 6-{count}", "open-last")).modal
    fields = first["fields"] + last["fields"]
    region = "region" if staff else "area"
    choices = {"format": "PDF", region: "Paris"} if redraw in ("staff-choices", "staff-two-choice") else {region: "Paris"}
    if staff and redraw.startswith("staff-two-name"):
        choices = {"format": "Annual", region: "Paris"}
    uncertain = ids if staff and (not classified or "unmarked" in redraw) else []
    assert [f["id"] for f in fields] == [*uncertain, *choices, *(f"p{i}" for i in range(1, 7-len(choices)))]
    assert [f["required"] for f in fields] == [False] * len(uncertain) + [True] * len(choices) + [False] * (6-len(choices))
    assert all(f["default"] == "Skip" for f in fields if f["id"] in uncertain)
    if uncertain:
        assert "The team can check this later." in gateway.transport.last_card()["text"]

    async def send(form, event, values):
        return await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id=event,
                                      custom_id=form["custom_id"], values=values)

    await send(first, "blank", {f["id"]: "" for f in first["fields"]})
    await send(last, "skip", {f["id"]: "" for f in last["fields"]})
    assert await sim.item("p1", tid) == item and not await kernel.claim("empty")
    if "format" in choices:
        await send(first, "partial", {region: "Paris", "format": ""})
        assert await sim.item("p1", tid) == item and not await kernel.claim("partial")
        await send(first, "no-region", {region: "", "format": choices["format"]})
        assert await sim.item("p1", tid) == item and not await kernel.claim("partial")
    await send(first, "choose", choices)
    await send(first, "duplicate", choices)
    run = await kernel.claim("pm", pilot_worker=staff)
    assert all(run["input"]["answers"][key] == value for key, value in choices.items())
    assert run["input"]["pm_questions"][0].get("handoff") == original[0].get("handoff")
    assert not run["input"]["answers"].get("log")
    assert {q["id"] for q in run["input"]["pm_questions"]} == {q["id"] for q in original}
    assert all(run["input"]["original_answers"]["region" if k == "area" else k] == value
               for k, value in choices.items())
    fake_harness.script("pm", {"outcome": "completed", "summary": "Received", "questions": [],
                               "document": {"kind": "task_contract", "markdown": "# Requirements"}})
    ctx = ExecutionContext(kernel=kernel, services={"settings": kernel_settings, "harness": fake_harness})
    result = await execute_pm(run, ctx)
    prompt = fake_harness.calls[-1].prompt
    if uncertain:
        assert "[log] Collect logs" in prompt and "[log] (skipped)" in prompt
    else:
        assert "[log] [internal] Collect logs" in prompt and assignment in prompt
        assert run["input"]["pm_questions"][0]["text"] == f"[internal] Collect logs\n{assignment}"
    if staff and redraw.startswith("staff-two"):
        assert "Check test output" in prompt
        if not uncertain:
            assert "[trace] [internal] Check test output" in prompt
            assert assignment in run["input"]["pm_questions"][1]["text"]
        assert not run["input"]["answers"].get("trace")
        if redraw.startswith("staff-two-name"):
            assert run["input"]["pm_questions"][2] == dict(original[2], handoff="user")
            assert "Report display name" in prompt
    assert not await kernel.claim("duplicate")
    await complete_pm(run, result)
    if staff:
        role_id, work_id = kernel.pilot_assignment(run)
        async with kernel.db.tx() as conn:
            completed = await machine.one(conn, """SELECT status, result FROM core.runs
                WHERE project_id=%s AND task_id=%s AND run_id=%s""", ("p1", tid, run["run_id"]))
            accepted = await machine.one(conn, """SELECT accepted_run, receipt FROM core.pilot_role_work
                WHERE project_id=%s AND role_id=%s AND work_id=%s""", ("p1", role_id, work_id))
            failures = await machine.one(conn, """SELECT count(*) AS n FROM core.task_events
                WHERE task_id=%s AND kind='card_item_shown' AND payload #>> '{content,decision}'='run_failed'""", (tid,))
            cursor = await machine.one(conn, """SELECT run_type, purpose, input FROM core.runs
                WHERE task_id=%s AND status='queued'""", (tid,))
        assert completed == {"status": "succeeded", "result": result}
        assert accepted == {"accepted_run": run["run_id"], "receipt": result["pilot_receipt"]["work"]}
        assert accepted["receipt"] == {key: value for key, value in result.items() if key != "pilot_receipt"}
        assert failures["n"] == 0
        current = await sim.item("p1", tid)
        assert not current or current["content"].get("decision") != "run_failed"
        assert (await sim.task(tid))["state"] == "supervising"
        assert (cursor["run_type"], cursor["purpose"], cursor["input"]["reason"]) == (
            "supervisor", "evaluate", "pm_completed")
        assert cursor["input"]["summary"] == result["summary"]
    await sim.assert_consistent()


@pytest.mark.parametrize("required", [True, False])
async def test_staff_owner_only_keeps_original_form(kernel, sim, required):
    from .test_scenarios import start_task, execute_next
    from .sim import pm

    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    questions = [dict(id="region", text="Region", handoff="user"),
                 dict(id="format", text="Format", handoff="user", required=required)]
    sim.script("pm_turn", pm("needs_input", questions=questions))
    sim.script("supervisor:evaluate", dict(decision="ask_staff", ask_staff=dict(role_id="reader", question="Check")))
    await sim.step()
    await sim.step()
    assert not await sim.item("p1", tid)
    retry = await kernel.claim("retry")
    assert "region" in retry["error"]["message"]
    await kernel.complete(retry, dict(decision="ask_user", questions=[dict(q, covers=[q["id"]]) for q in questions]))
    assert (await sim.item("p1", tid))["content"]["questions"] == [
        dict(q, covers=[q["id"]], required=q.get("required", True)) for q in questions]
    assert not await kernel.claim("unexpected")
    await sim.assert_consistent()


@pytest.mark.parametrize("problem", ["missing", "suggested", "duplicate", "conflict", "reversed", "unknown",
                                     "empty", "wait", "approval", "staff", "single-sided"])
async def test_routing_rejects_incomplete_or_conflicting_coverage(kernel, sim, problem):
    from .test_scenarios import start_task, execute_next
    from .sim import pm, relay, next_step

    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    original = [dict(id="format", text="Display name", handoff="user"),
                dict(id="log", text="Check logs", handoff="internal")]
    tech = dict(covers=["log"], route="internal", producer="Build team", receipt_kind="internal",
                condition="Build finished")
    decision = dict(relay("format"), question_routes=[tech])
    if problem == "missing":
        decision["questions"] = []
    elif problem == "suggested":
        decision["questions"] = []
        decision["suggested"] = {"format": {"answer": "Annual"}}
    elif problem in ("duplicate", "conflict", "reversed"):
        decision["questions"].append(dict(id="other", text="Other", covers=["format"],
                                          handoff="user" if problem == "duplicate" else "internal"))
        if problem == "reversed":
            decision["questions"].reverse()
    elif problem in ("unknown", "empty"):
        decision["questions"][0]["covers"] = ["unknown"] if problem == "unknown" else []
    elif problem == "wait":
        decision = dict(decision="wait_for_receipt", condition="Build finished", receipt_kind="internal",
                        question_routes=[tech, dict(covers=["format"], route="internal",
                                                   producer="Build team", condition="Build finished",
                                                   receipt_kind="internal")])
    elif problem == "approval":
        decision = next_step("design")
    elif problem == "staff":
        decision = dict(decision="ask_staff", ask_staff=dict(role_id="reader", question="Check logs", covers=["log"]),
                        question_routes=[dict(covers=["log"], route="internal", role_id="reader")])
    elif problem == "single-sided":
        original[1].pop("handoff")
    sim.script("pm_turn", pm("needs_input", questions=original))
    await sim.step()
    run = await kernel.claim("evaluate")
    await kernel.complete(run, decision)
    assert not await sim.item("p1", tid)
    retry = await kernel.claim("retry")
    assert retry["run_id"] == run["run_id"] and retry["error"]["type"] == "invalid_result"
    assert retry["input"]["pm_questions"] == original and not (await sim.task(tid))["approvals"]
    assert not await kernel.claim("extra")
    await kernel.complete(retry, dict(relay("format"), question_routes=[
        dict(covers=["log"], route="uncertain", recommendation="Skip", explanation="The team can check later.")]))
    card = await sim.item("p1", tid)
    assert [q["required"] for q in card["content"]["questions"]] == [True, False]
    for value in ("", " ", None):
        with pytest.raises(ValueError):
            await kernel.act("p1", card["item_id"], "submit", {"answers": {"c_format": value, "log": "Skip"}})
        assert await sim.item("p1", tid) == card and not await kernel.claim("empty")
    await kernel.act("p1", card["item_id"], "submit", {"answers": {"c_format": "Annual"}})
    follow = await kernel.claim("pm")
    assert follow["input"]["original_answers"] == {"format": "Annual", "log": None}
    assert not await kernel.claim("duplicate")
    await sim.assert_consistent()


async def test_routing_retry_keeps_all_missing_ids_and_recovers(kernel, sim, fake_harness, project_files):
    from .test_scenarios import start_task, execute_next
    from .sim import pm, relay
    from assistant_kernel.core.dispatch import ExecutionContext
    from assistant_kernel.core.executors.supervisor import execute_supervisor

    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    ids = [f"field_{n:03d}" for n in range(60)]
    questions = [dict(id=key, text="Confirm " + key, handoff="user") for key in ids]
    sim.script("pm_turn", pm("needs_input", questions=questions))
    await sim.step()
    for attempt in range(3):
        run = await kernel.claim("evaluate")
        if attempt == 1:
            fake_harness.script("supervisor", relay(ids[0]))
            result = await execute_supervisor(run, ExecutionContext(kernel, {
                "settings": kernel.settings, "harness": fake_harness}))
            diagnostic = fake_harness.calls[-1].prompt.split("Previous result rejected by Kernel")[-1]
            assert all(key in diagnostic for key in ids[1:])
        else:
            result = relay(ids[0])
        await kernel.complete(run, result)
    item = await sim.item("p1", tid)
    assert cards.internal_wait(item) and not cards.actionable(await kernel.card("p1"))
    assert all(key in item["content"]["question_batch"]["routing_error"] for key in ids[1:])
    await kernel.receive("p1", role="pm", text="Check all the fields")
    retry = await kernel.claim("retry")
    assert retry["input"]["pm_questions"] == questions
    await kernel.complete(retry, relay(*ids))
    item = await sim.item("p1", tid)
    assert [q["covers"][0] for q in item["content"]["questions"]] == ids
    await sim.assert_consistent()


async def test_routing_preserves_private_fields_and_clears_reassigned_drafts(kernel, sim):
    from .test_scenarios import start_task, execute_next
    from .sim import pm, relay

    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    private = [dict(id="key", text="Access", credential=dict(key="sample", purpose="read", service="sample")),
               dict(id="model", text="Model", model_setup=dict(capability="asr", purpose="sample.transcribe"))]
    ordinary = [dict(id=key, text=key, handoff="user") for key in ("name", "area")]
    sim.script("pm_turn", pm("needs_input", questions=ordinary + private))
    await sim.step()
    run = await kernel.claim("evaluate")
    assert run["input"]["pm_questions"] == ordinary
    await kernel.complete(run, relay("name", "area"))
    card = await sim.item("p1", tid)
    assert card["content"]["questions"][-2:] == private
    await kernel.save_draft("p1", tid, {"c_name": "Annual"})
    await kernel.receive("p1", role="pm", text="Redraw the card")
    proposal = relay("name", "area")
    proposal["questions"][0]["id"] = "new_name"
    proposal["questions"][1]["id"] = "c_name"
    sim.script("supervisor:review_input", dict(decision="upgrade", item=proposal))
    await sim.step()
    updated = await sim.item("p1", tid)
    assert updated["item_id"] != card["item_id"] and updated["content"]["questions"][-2:] == private
    assert not (await kernel.card("p1"))["drafts"][str(tid)]["c_name"]
    with pytest.raises(ValueError, match="key"):
        await kernel.act("p1", updated["item_id"], "submit", {"answers": {"new_name": "Annual", "c_name": "Paris"}})
    assert await sim.item("p1", tid) == updated and not await kernel.claim("missing")
    await sim.assert_consistent()


@pytest.mark.parametrize("case", ["same", "same-duplicate", "old", "basis", "candidate", "condition",
                                  "legacy-same", "legacy-candidate", "legacy-disabled"])
async def test_default_manifest_during_review(kernel, sim, kernel_settings, case):
    import os
    from datetime import datetime
    from psycopg.types.json import Jsonb
    from assistant_kernel.core.kernel import Kernel
    from assistant_kernel.core.vault_sync import _sync_internal_receipts

    tid = (await kernel.receive("p1", role="pm", text="Check handoff"))["task_id"]
    wait = dict(decision="wait_for_receipt", receipt_kind="internal", condition="Await proof")
    sim.script("supervisor:evaluate", wait)
    await sim.step()
    first = await sim.item("p1", tid)
    if case.startswith("legacy"):
        first["content"]["receipt_requirement"].pop("bundle_sha")
        async with kernel.db.tx() as c:
            # Model the post1 display in the original evaluation transaction.
            await c.execute("UPDATE core.task_events SET payload=jsonb_set(payload, '{content,receipt_requirement}', %s) "
                            "WHERE task_id=%s AND kind='card_item_shown' AND payload->>'item_id'=%s",
                            (Jsonb(first["content"]["receipt_requirement"]), tid, first["item_id"]))
            await c.execute("UPDATE core.interactions SET items=%s WHERE project_id='p1' AND status='open'",
                            (Jsonb([first]),))
    path = kernel_settings.data_root / "vaults/p1/runs" / str(tid) / "work/handoff/SHA256SUMS.txt"
    path.parent.mkdir(parents=True)
    await kernel.receive("p1", role="pm", text="Progress")
    run = await kernel.claim("review")
    assert run["input"]["reason"] == "dependency_update"
    temp = path.with_suffix(".tmp")
    temp.write_bytes(b"a" * 64 + b"  proof.txt\n")
    if case == "old":
        stamp = datetime.fromisoformat(first["created_at"]).timestamp() - 1
        os.utime(temp, (stamp, stamp))
    temp.replace(path)
    if case == "same-duplicate":
        await kernel.receive("p1", role="pm", text=" Progress ", external_event_id="repeat")
    assert not await _sync_internal_receipts(kernel, kernel_settings)
    if case in ("basis", "candidate", "legacy-candidate"):
        change = {"task_contract": {"sha256": "other"}} if case == "basis" else {
            "implementation_report": {"bundle_sha": "git:other"}}
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.tasks SET documents=documents || %s WHERE task_id=%s", (Jsonb(change), tid))
    if case == "condition":
        wait["condition"] = "Await another proof"
    if case == "legacy-disabled":
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.projects SET status='archived' WHERE project_id='p1'")
    await kernel.complete(run, wait)
    second = await sim.item("p1", tid)
    assert second["item_id"] != first["item_id"]
    assert cards.internal_wait(second) and not cards.actionable(await kernel.card("p1"))
    same = case in ("same", "same-duplicate", "legacy-same")
    assert second["content"].get("wait_since") == (first["created_at"] if same or case == "old" else None)
    assert await _sync_internal_receipts(kernel, kernel_settings) == int(same)
    if same:
        review = await kernel.claim("check")
        assert review["input"]["producer_manifest"]["uri"] == "workspace://run_work/handoff/SHA256SUMS.txt"
        await kernel.complete(review, wait)
    else:
        assert await sim.item("p1", tid) == second
    restarted = Kernel(kernel_settings, triage=False)
    for _ in range(2):
        assert not await _sync_internal_receipts(restarted, kernel_settings)
    assert not await restarted.claim("repeat")
    await sim.assert_consistent()


@pytest.mark.parametrize("new_material", [False, True])
async def test_routing_inflight_duplicate_preserves_required_questions(kernel, sim, new_material):
    from .test_scenarios import start_task, execute_next
    from .sim import pm, relay

    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    questions = [dict(id=key, text=key, handoff="user") for key in ("region", "display")]
    sim.script("pm_turn", pm("needs_input", questions=questions))
    await sim.step()
    for _ in range(3):
        await kernel.complete(await kernel.claim("evaluate"), relay("region"))
    wait = await sim.item("p1", tid)
    assert cards.internal_wait(wait)
    await kernel.receive("p1", role="pm", text="Check again", external_event_id="first")
    run = await kernel.claim("verify")
    assert run["input"]["reason"] == "dependency_update"
    assert run["input"]["pm_questions"] == questions
    await kernel.receive("p1", role="pm", text="Check again", external_event_id="duplicate")
    if new_material:
        await kernel.receive("p1", role="pm", text="New evidence", external_event_id="fresh")
    await kernel.complete(run, relay("region"))
    if new_material:
        updated = await kernel.claim("fresh")
        assert updated["input"]["text"] == "New evidence"
        assert updated["input"]["pm_questions"] == questions
        run = updated
        await kernel.complete(run, relay("region"))
    async with kernel.db.tx() as c:
        events = await (await c.execute(
            "SELECT kind FROM core.task_events WHERE task_id=%s AND kind IN ('internal_evidence', 'supervisor_reevaluate')",
            (tid,))).fetchall()
    assert [row["kind"] for row in events].count("internal_evidence") == 1 + int(new_material)
    assert [row["kind"] for row in events].count("supervisor_reevaluate") == int(new_material)
    assert await sim.item("p1", tid) is None
    retry = await kernel.claim("retry")
    assert retry["run_id"] == run["run_id"] and "display" in retry["error"]["message"]
    assert retry["input"]["pm_questions"] == questions
    assert not await kernel.claim("premature", run_types=("pm_turn", "role_turn"))
    await kernel.complete(retry, relay("region", "display"))
    item = await sim.item("p1", tid)
    assert [q["covers"] for q in item["content"]["questions"]] == [["region"], ["display"]]
    answers = {"c_region": "Paris", "c_display": "Annual"}
    for key in answers:
        with pytest.raises(ValueError):
            await kernel.act("p1", item["item_id"], "submit", {"answers": {key: answers[key]}})
        assert await sim.item("p1", tid) == item and not await kernel.claim("missing")
    await kernel.act("p1", item["item_id"], "submit", {"answers": answers}, external_event_id="submit")
    assert (await kernel.act("p1", item["item_id"], "submit", {"answers": answers},
                             external_event_id="submit"))["action"] == "duplicate"
    follow = await kernel.claim("pm")
    assert follow["input"]["original_answers"] == {"region": "Paris", "display": "Annual"}
    assert not await kernel.claim("extra")
    await kernel.complete(follow, pm("completed"))
    assert (await sim.task(tid))["state"] == "supervising"
    await sim.assert_consistent()


@pytest.mark.parametrize("decision", ["ask_user", "relay_pm_questions"])
@pytest.mark.parametrize("choices", [None, ["PDF", "CSV"], []])
async def test_routing_redraw_keeps_single_choice(kernel, sim, decision, choices):
    from .test_scenarios import start_task, execute_next
    from .sim import pm, relay
    from .test_gateway import GatewayService, GatewayConfig, ProjectChannels, FakeTransport, PM_CH, click, SUP_CH, USER

    tid = await start_task(kernel, sim)
    await execute_next(kernel, sim, tid, "requirements")
    original = dict(id="format", text="Format", handoff="user", single_choice=True, options=["PDF", "CSV"])
    preferences = [dict(id=f"p{i}", text="Preference", required=False) for i in range(5)]
    sim.script("pm_turn", pm("needs_input", questions=[*preferences, original]))
    sim.script("supervisor:evaluate", relay("format", *(q["id"] for q in preferences)))
    await sim.drain()
    await kernel.receive("p1", role="pm", text="Clarify the format")
    field = dict(id="format", text="Report format", covers=["format"])
    if choices is not None:
        field["options"] = choices
    fields = [dict(q, covers=[q["id"]]) for q in preferences] + [field]
    sim.script("supervisor:review_input", dict(decision="upgrade", item=dict(decision=decision, questions=fields)))
    await sim.step()
    item = await sim.item("p1", tid)
    config = GatewayConfig(guild_id="g", allowed_user_ids=frozenset({USER}),
                           projects={"p1": ProjectChannels("p1", PM_CH, SUP_CH)})
    gateway = GatewayService(kernel, config, FakeTransport())
    await gateway.sync_cards()
    first = (await click(gateway, "Answer 1-5")).modal
    await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="skip",
                           custom_id=first["custom_id"], values={q["id"]: "" for q in preferences})
    modal = (await click(gateway, "Answer 6", "last")).modal

    async def submit(event, text):
        await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id=event,
                               custom_id=modal["custom_id"], values={"format": text})

    await submit("combined", "PDF / CSV")
    assert await sim.item("p1", tid) == item and not await kernel.claim("invalid")
    assert item["content"]["questions"][-1]["options"] == original["options"]
    await submit("valid", "PDF")
    await submit("repeat", "PDF")
    assert (await kernel.claim("pm"))["input"]["original_answers"]["format"] == "PDF"
    assert not await kernel.claim("duplicate")
    await sim.assert_consistent()

@pytest.mark.parametrize("stage", ["prebuild", "redraw", "operate", "expanded"])
@pytest.mark.parametrize("kind", ["internal", "external"])
async def test_legacy_pm_wait_at_actual_stage(kernel, sim, monkeypatch, stage, kind):
    from .test_scenarios import start_task, to_build
    from .test_operations import start_operation
    from .sim import pm, report, next_step

    if stage in ("operate", "expanded"):
        tid = (await start_operation(kernel))["task_id"]
        kernel.triage = False
        scope = dict(effect="maintained_files", targets=["product/a.py"], verification="test")
        sim.script("pm_turn", pm("completed", report=report("task_contract", "one", operation_scope=scope)))
        if stage == "expanded":
            sim.script("supervisor:evaluate", next_step("build"), next_step("operate"), next_step("build"))
            expanded = dict(scope, targets=["product/a.py", "product/b.py"])
            sim.script("pm_turn", pm("return_to_requirements"),
                       pm("completed", report=report("task_contract", "two", operation_scope=expanded)))
            await sim.drain()
            await kernel.act("p1", (await sim.item("p1", tid))["item_id"], "execute")
            sim.script("pm_turn", pm("completed"))
        await sim.step()
    else:
        tid = await start_task(kernel, sim)
        if stage == "prebuild":
            await to_build(kernel, sim, tid)
            sim.script("pm_turn", pm("completed"))
        else:
            sim.script("supervisor:evaluate", dict(decision="ask_user", questions=[dict(id="a", text="Question")]))
        await sim.step()

    # Reproduce the post1 wire format at display time, including its event.
    make_item = machine._supervisor_item

    def post1_item(*args):
        item = make_item(*args)
        content = item["content"]
        if content.get("wait_for_receipt"):
            req = content["receipt_requirement"]
            req.pop("bundle_sha")
            if kind == "external":
                req.pop("basis")
            content.pop("summary")
            content["questions"] = [dict(id="receipt_run", text="Evidence", required=False)]
        return item

    monkeypatch.setattr(machine, "_supervisor_item", post1_item)
    wait = dict(decision="wait_for_receipt", receipt_kind=kind, condition="Await proof")
    if stage == "redraw":
        await kernel.receive("p1", role="pm", text="Update")
        sim.script("supervisor:review_input", dict(decision="upgrade", item=wait))
    else:
        sim.script("supervisor:evaluate", wait)
    await sim.step()
    before = await sim.task(tid)
    assert cards.dependency(await sim.item("p1", tid))
    assert not cards.actionable(await kernel.card("p1"))
    await kernel.receive("p1", role="pm", text="New proof", external_event_id="first")
    run = await kernel.claim("verify")
    assert str(run["task_id"]) == str(tid) and run["input"]["reason"] == "dependency_update"
    await kernel.receive("p1", role="pm", text="New proof", external_event_id="repeat")
    await kernel.complete(run, dict(decision="wait_for_receipt", condition="Check the proof"))
    after = await sim.task(tid)
    assert all(before[key] == after[key] for key in ("approvals", "documents", "stage"))
    assert not await kernel.claim("extra")
    await sim.assert_consistent()
