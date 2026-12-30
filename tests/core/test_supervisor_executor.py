"""Phase 2c: PM and Supervisor both run through their real executors against a scripted model."""
from __future__ import annotations

import pytest

from assistant_kernel.core.dispatch import Dispatcher
from assistant_kernel.core.executors import build_executors

from .test_dispatch import settle
from .test_stage_roles import formal_stage_context  # noqa: F401


@pytest.fixture
def dispatcher(kernel, kernel_settings, fake_harness, project_files):
    return Dispatcher(kernel, build_executors(), services={"settings": kernel_settings, "harness": fake_harness})


def propose(target, instruction="继续", message="下一步"):
    return {"decision": "propose_next", "target_stage": target, "instruction": instruction, "message": message}


async def test_mainline_with_real_executors(kernel, sim, dispatcher, fake_harness):
    task_id = (await kernel.receive("p1", role="pm", text="帮我做个日报工具"))["task_id"]
    fake_harness.script("supervisor", propose("requirements", "梳理日报工具的需求", "我先让 PM 梳理需求"))
    await settle(dispatcher)
    start_prompt = fake_harness.calls[-1].prompt
    assert "帮我做个日报工具" in start_prompt and "Reason for this evaluation: start" in start_prompt
    assert "- design: not possible now" in start_prompt                     # Kernel tells Supervisor the gates
    item = await sim.item("p1", task_id)
    assert item["content"]["message"] == "我先让 PM 梳理需求"
    await kernel.act("p1", item["item_id"], "execute")

    fake_harness.script("pm", {"outcome": "needs_input", "summary": "要确认读者", "document": None,
                               "questions": [{"id": "q1", "text": "日报给谁看？"}]})
    fake_harness.script("supervisor", {"decision": "relay_pm_questions", "message": "请回答",
                                       "questions": [{"id": "c1", "text": "日报主要给谁看？", "options": ["自己", "团队"],
                                                      "covers": ["q1"]}]})
    await settle(dispatcher)
    assert "[q1] (required) 日报给谁看？" in fake_harness.calls[-1].prompt
    await kernel.act("p1", (await sim.item("p1", task_id))["item_id"], "submit", {"answers": {"c1": "团队"}})

    fake_harness.script("pm", {"outcome": "completed", "summary": "需求完成", "questions": [],
                               "document": {"kind": "task_contract", "markdown": "# 需求\n- 给团队看"}})
    fake_harness.script("supervisor", propose("design", "按需求设计方案", "需求已写好，请确认后进入设计"))
    await settle(dispatcher)
    evaluate_prompt = fake_harness.calls[-1].prompt
    assert "# 需求\n- 给团队看" in evaluate_prompt
    assert "design: possible (executing it also approves requirements)" in evaluate_prompt
    item = await sim.item("p1", task_id)
    assert item["content"]["approve"] == ["requirements"]
    await kernel.act("p1", item["item_id"], "execute")
    task = await sim.task(task_id)
    assert (task["state"], task["stage"]) == ("pm", "design")
    await sim.assert_consistent()


async def test_consultation_reply_does_not_touch_the_task(kernel, sim, dispatcher, fake_harness):
    task_id = (await kernel.receive("p1", role="pm", text="做日报"))["task_id"]
    fake_harness.script("supervisor", propose("requirements"))
    await settle(dispatcher)
    before = await sim.task(task_id)
    await kernel.receive("p1", role="supervisor", text="现在卡在哪一步？")
    fake_harness.script("supervisor", {"reply": "在等你确认需求分析的指令。"})
    await settle(dispatcher)
    consult_prompt = fake_harness.calls[-1].prompt
    assert "现在卡在哪一步？" in consult_prompt and "[next_step]" in consult_prompt
    assert '## Previous result rejected by Kernel' not in consult_prompt
    assert (await sim.outbound("p1"))[-1]["body"]["text"] == "在等你确认需求分析的指令。"
    assert (await sim.task(task_id))["state_revision"] == before["state_revision"]


async def test_new_pm_channel_input_is_reviewed_against_the_card(kernel, sim, dispatcher, fake_harness):
    task_id = (await kernel.receive("p1", role="pm", text="做日报"))["task_id"]
    fake_harness.script("supervisor", propose("requirements", "做日报需求"))
    await settle(dispatcher)
    old = await sim.item("p1", task_id)
    await kernel.receive("p1", role="pm", text="不对，改成周报")
    fake_harness.script("supervisor", {"decision": "upgrade", "item": propose("requirements", "做周报需求", "已改为周报")})
    await settle(dispatcher)
    assert "不对，改成周报" in fake_harness.calls[-1].prompt
    new = await sim.item("p1", task_id)
    assert new["item_id"] != old["item_id"] and new["content"]["instruction"] == "做周报需求"


@pytest.mark.parametrize('incomplete', [{'message': '继续暂停'}, {'decision': None, 'message': '继续暂停'}])
async def test_completed_pm_message_only_repaired_into_external_wait(kernel, sim, dispatcher, fake_harness, incomplete):
    tid = (await kernel.receive('p1', role='pm', text='Check offline work'))['task_id']
    fake_harness.script('supervisor', propose('requirements'))
    await settle(dispatcher)
    await kernel.act('p1', (await sim.item('p1', tid))['item_id'], 'execute')
    fake_harness.script('pm', {'outcome': 'completed', 'summary': 'Offline work done, waiting on maintenance',
                               'questions': [], 'document': None})
    condition = 'Maintenance receipt confirming the approved environment is ready'
    fake_harness.script('supervisor', incomplete, {'decision': 'wait_for_receipt', 'receipt_kind': 'external',
                                                  'condition': condition})
    await settle(dispatcher)
    evaluation, repair = fake_harness.calls[-2:]
    assert 'Reason for this evaluation: pm_completed' in evaluation.prompt
    assert 'wait_for_receipt' in next(line for line in evaluation.prompt.splitlines() if 'relay_pm_questions |' in line)
    assert repair.physical_session_id and 'omitted a required decision' in repair.prompt
    card = await sim.item('p1', tid)
    assert card['content']['wait_for_receipt'] and card['content']['message'] == condition
    assert (await sim.task(tid))['state'] == 'awaiting_user'
    assert await kernel.claim('worker') is None


async def test_invalid_supervisor_output_is_retried(kernel, sim, dispatcher, fake_harness):
    task_id = (await kernel.receive("p1", role="pm", text="做日报"))["task_id"]
    fake_harness.script("supervisor", {"decision": "jump_to_build"}, propose("requirements"))
    await settle(dispatcher)
    assert (await sim.item("p1", task_id))["kind"] == "next_step"
    first, retry = fake_harness.calls[-2:]
    heading = '## Previous result rejected by Kernel'
    assert heading not in first.prompt and heading in retry.prompt
    assert 'unsupported Supervisor decision' in retry.prompt and 'jump_to_build' in retry.prompt
    a, b = [call.prompt_cache['prompt_cache'] for call in (first, retry)]
    assert a['stable_prefix_match'] and b['stable_prefix_match']
    assert a['stable_prefix_sha256'] == b['stable_prefix_sha256']
    assert a['stable_prefix_chars'] == b['stable_prefix_chars']
    assert 'On the first blocked staff_result evaluation' in first.prompt[:a['stable_prefix_chars']]
    assert retry.prompt.index(heading) >= b['stable_prefix_chars']
    assert await kernel.claim('no-extra-turn') is None
    await sim.assert_consistent()


async def test_diagnostic_only_for_nonempty_invalid_evaluation_retries(kernel, sim, dispatcher, fake_harness):
    import json

    from assistant_kernel.core.dispatch import ExecutionContext
    from assistant_kernel.core.executors.supervisor import execute_supervisor

    await kernel.receive('p1', role='pm', text='Plan the report')
    first = await kernel.claim('fixture-worker', run_types=('supervisor',))
    assert first['max_attempts'] == 3
    await kernel.fail(first, {'type': 'invalid_result', 'message': '  '})
    second = await kernel.claim('fixture-worker', run_types=('supervisor',))
    fake_harness.script('supervisor', propose('requirements'))
    await execute_supervisor(second, ExecutionContext(kernel, {'settings': kernel.settings, 'harness': fake_harness}))
    heading = '## Previous result rejected by Kernel'
    assert heading not in fake_harness.calls[-1].prompt
    reason = 'a"\n' + 'b' * 400
    await kernel.fail(second, {'type': 'invalid_result', 'message': reason})
    fake_harness.script('supervisor', propose('requirements'))
    await settle(dispatcher)
    call = fake_harness.calls[-1]
    assert call.prompt.index(heading) >= call.prompt_cache['prompt_cache']['stable_prefix_chars']
    assert json.dumps(reason[:400]) in call.prompt and 'b' * 400 not in call.prompt
    assert 'without repeating the rejected result or changing authority' in call.prompt
    assert await kernel.claim('no-extra-turn') is None
    await sim.assert_consistent()


async def test_lease_retry_has_no_validation_diagnostic(kernel, sim, dispatcher, fake_harness):
    tid = (await kernel.receive('p1', role='pm', text='Plan the report'))['task_id']
    first = await kernel.claim('fixture-worker', run_types=('supervisor',))
    await kernel.fail(first, {'type': 'lease_expired', 'message': 'fixture lease expired'}, retryable=True)
    fake_harness.script('supervisor', propose('requirements'))
    await settle(dispatcher)
    assert (await sim.item('p1', tid))['kind'] == 'next_step'
    assert '## Previous result rejected by Kernel' not in fake_harness.calls[-1].prompt
    await sim.assert_consistent()


OWNER_OPTIONS = ['延期该项', '调整验收', '等待外部任务']
EDIT = '将“数量”改为“库存件数”。'


@pytest.mark.parametrize('disposition', [
    'wait', 'owner_choice', 'withdrawn_scope', 'changed_reviewer', 'ordinary_gap',
    'external_source', 'edit_only', 'already_decided', 'missing_capability', 'no_producer',
    'capability_with_edit', 'producer_with_edit', 'ambiguous', 'revoked_after', 'changed_after',
])
async def test_blocked_review_keeps_originating_revision(kernel, sim, formal_stage_context, fake_harness, project_files, disposition):
    from assistant_kernel.core import cards, design_checks
    from assistant_kernel.core.executors.supervisor import execute_supervisor
    from assistant_kernel.core.gateway.render import render_item
    from .test_design_checks import design_ready, staff_call, submit
    from .test_review_proof import demo_probe, grant_for, response
    ctx = formal_stage_context
    ctx.services['harness'] = fake_harness
    tid = await design_ready(ctx, sim)
    scope = await grant_for(kernel, tid)
    fake_harness.preflight_review = demo_probe
    wait = dict(decision='wait_for_receipt', receipt_kind='internal', condition='Owner has receipt R pending')
    sim.script('supervisor:evaluate', wait)
    await sim.step()
    old = await sim.item('p1', tid)
    # The task ledger abbreviates card revisions to 300 characters. The decisive clause is after that.
    note = 'Review the updated evidence. ' + ('Approved fixture context. ' * 16) + 'Keep the manual option in scope.'
    gap = {
        'missing_capability': '维护方确认原系统没有交接时间接口。',
        'no_producer': '数据持有人确认授权内无人能出具交接凭证。',
        'capability_with_edit': '维护方确认原系统没有交接时间接口。',
        'producer_with_edit': '数据持有人确认授权内无人能出具交接凭证。',
        'ordinary_gap': '目前未见凭证，先核对授权内的来源。',
        'external_source': '外部维护方已接受任务，等待交接凭证。',
        'edit_only': '内部负责人可补证。',
        'already_decided': '已有批准的延期安排，待维护方提供凭证。',
        'ambiguous': '数据持有人确认授权内无人能出具交接凭证。',
        'revoked_after': '维护方确认原系统没有交接时间接口。',
        'changed_after': '维护方确认原系统没有交接时间接口。',
    }.get(disposition)
    edit = EDIT if gap and disposition not in ('missing_capability', 'no_producer', 'ordinary_gap',
                                               'external_source', 'already_decided') else ''
    if gap:
        note = 'PRIVATE_FIXTURE ' + '内部核查材料。' * 50 + gap + edit
        if disposition == 'already_decided':
            note += '负责人已批准延期，按原安排执行。'
    await kernel.act('p1', old['item_id'], 'revise', {'text': note})
    run = await staff_call(kernel, sim)
    outcome = response(run)
    if gap:
        outcome['summary'] = outcome['design_review']['finding'] = gap
        outcome['feasibility']['items'][0]['evidence'] = gap
    outcome['design_review']['verdict'] = outcome['feasibility']['verdict'] = 'blocked'
    for item in outcome['feasibility']['items']:
        item['verdict'] = 'blocked'
    await submit(ctx, run, outcome)
    assert note not in fake_harness.calls[-1].prompt  # never send the private revision to the reviewer
    follow = await kernel.claim('fixture-supervisor', run_types=('supervisor',))
    assert follow['input']['reason'] == 'staff_result'
    assert follow['input']['consulted_role']['design_check']['state'] == 'blocked'
    if disposition == 'withdrawn_scope':
        scope.unlink()  # private grant in this test's temporary directory
    elif disposition == 'changed_reviewer':
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.pilot_roles SET config_sha256=%s WHERE project_id='p1' AND role_id='review'", ('c' * 64,))
    question = dict(decision='ask_user', questions=[{'id': 'scope', 'text': 'Keep the manual option only?'}])
    waiting = disposition != 'owner_choice'
    decision = wait if waiting else question
    if disposition == 'external_source':
        decision = dict(decision='wait_for_receipt', receipt_kind='external', condition=gap)
    elif disposition == 'edit_only':
        decision = dict(propose('design', '更新列名。' + edit), revision_edit=edit)
    elif disposition == 'already_decided':
        decision = dict(wait, condition=gap)
    elif disposition == 'ordinary_gap':
        decision = dict(wait, condition='PM 核对授权来源，收到凭证后恢复。')
    elif gap:
        waiting = False
        question = dict(id='scope', required=True, single_choice=True, options=OWNER_OPTIONS,
                        text='invoice.valid ' + gap + '无法验收。请选择 1 延期该项，2 调整验收，3 等待外部任务。' + edit)
        decision = dict(decision='ask_user', questions=[question],
                        message='建议延期，待凭证可用时恢复。调整验收须重新确认，缺替代标准时不可行。'
                                '等待外部任务须有维护方承接并交付凭证，无来源时不可行。')
    fake_harness.script('supervisor', decision)
    answer = await execute_supervisor(follow, ctx)
    prompt = fake_harness.calls[-1].prompt
    assert 'Earlier card revision that requested this review' in prompt and note in prompt
    assert 'assistant-goal-supervisor (6.26.0)' in prompt
    assert 'On the first blocked staff_result evaluation' in prompt
    assert 'Number these options in questions[].text' in prompt
    assert 'Defer this item' in prompt and 'Change acceptance' in prompt and 'Wait for an external task' in prompt
    stale = disposition in ('withdrawn_scope', 'changed_reviewer')
    assert ('This review is historical only' in prompt) == stale
    assert ('A blocked verdict prevents build' in prompt) != stale
    before = await kernel.get_task(tid)
    check = before['documents']['design_check']
    async with kernel.db.tx() as c:
        _, _, _, source = await design_checks.routing_context(c, kernel.settings, before, check)
    assert source['note'] == note
    await kernel.complete(follow, answer)
    current = await sim.item('p1', tid)
    if gap and disposition in ('edit_only', 'external_source'):
        if disposition == 'edit_only':
            assert current['content']['target_stage'] == 'design' and edit in current['content']['instruction']
        else:
            assert cards.waits_for_external_receipt(current) and gap in render_item(current)['text']
        assert 'PRIVATE_FIXTURE' not in str(current)
        assert not (await kernel.get_task(tid))['approvals'].get('design')
        assert await kernel.claim('no-extra-turn', pilot_worker=True) is None
        await sim.assert_consistent()
        return
    assert current['item_id'] != old['item_id'] and current['kind'] == 'questions'
    assert bool(cards.internal_wait(current)) == waiting
    assert note not in str(current['content'])
    assert 'design' not in (await kernel.get_task(tid))['approvals']
    assert await kernel.claim('no-extra-turn') is None
    await sim.assert_consistent()
    if gap and not waiting:
        assert current['content']['questions'] == [question]
        rendered = render_item(current)['text']
        assert ' / '.join(OWNER_OPTIONS) in rendered and gap in rendered
        assert 'PRIVATE_FIXTURE' not in str(current)
        assert (EDIT in rendered) == bool(edit)
        if edit:
            assert note.index(edit) > 300
        for invalid in ('', ' / '.join(OWNER_OPTIONS)):
            with pytest.raises(ValueError):
                await kernel.act('p1', current['item_id'], 'submit', {'answers': {'scope': invalid}})
        assert (await sim.item('p1', tid))['item_id'] == current['item_id']
        if disposition == 'revoked_after':
            scope.unlink()
        elif disposition == 'changed_after':
            async with kernel.db.tx() as c:
                await c.execute("UPDATE core.pilot_roles SET config_sha256=%s WHERE project_id='p1' AND role_id='review'",
                                ('c' * 64,))
        choice = {'producer_with_edit': OWNER_OPTIONS[1], 'missing_capability': OWNER_OPTIONS[2],
                  'capability_with_edit': OWNER_OPTIONS[2], 'ambiguous': '延期该项，同时调整验收'}.get(
                      disposition, OWNER_OPTIONS[0])
        await kernel.act('p1', current['item_id'], 'submit', {'answers': {'scope': choice}})
        resumed = await kernel.claim('resume-original-task', run_types=('supervisor',))
        assert str(resumed['task_id']) == str(tid) and resumed['input']['reason'] == 'answers'
        if disposition == 'ambiguous':
            followup = dict(decision='ask_user', questions=[dict(question, text='只能选一项。' + question['text'])])
        elif disposition in ('revoked_after', 'changed_after'):
            followup = dict(wait, condition='PM 重新核实授权及版本后恢复。' + edit)
        elif choice == OWNER_OPTIONS[2] and not edit:
            followup = dict(wait, condition='PM 核实外部任务来源，取得承接证明后恢复。')
        elif choice == OWNER_OPTIONS[2]:
            followup = propose('design', edit + '等待外部任务，PM 核实承接方及凭证。', message='等待外部核实。' + edit)
        else:
            followup = propose('requirements', choice + '须重新确认。' + edit, message='请确认调整范围。' + edit)
        fake_harness.script('supervisor', followup)
        result = await execute_supervisor(resumed, ctx)
        prompt = fake_harness.calls[-1].prompt
        assert question['text'] + ': ' + choice in prompt
        assert 'On answers, recheck current authority, versions and evidence.' in prompt
        await kernel.complete(resumed, result)
        card = await sim.item('p1', tid)
        assert 'PRIVATE_FIXTURE' not in str(card)
        assert (EDIT in render_item(card)['text']) == bool(edit)
        if disposition == 'ambiguous':
            assert len(card['content']['questions']) == 1 and card['content']['questions'][0]['id'] == 'scope'
        elif 'target_stage' in followup:
            assert card['content']['target_stage'] == followup['target_stage']
            assert choice in card['content']['instruction']
            assert (EDIT in card['content']['instruction']) == bool(edit)
        else:
            assert cards.internal_wait(card)
        after = await kernel.get_task(tid)
        assert after['documents']['solution_design'] == before['documents']['solution_design']
        assert after['approvals'] == before['approvals'] and not after['approvals'].get('design')
        async with kernel.db.tx() as c:
            assert await design_checks.build_blocked(c, kernel.settings, after)
            _, _, live, source = await design_checks.routing_context(c, kernel.settings, after, check)
            assert source['note'] == note
            assert live == (disposition not in ('revoked_after', 'changed_after'))
        assert await kernel.claim('no-extra-turn', pilot_worker=True) is None
        await sim.assert_consistent()
        return
    if waiting:
        await kernel.act('p1', current['item_id'], 'revise', {'text': 'Receipt R arrived'})
    else:
        await kernel.act('p1', current['item_id'], 'submit', {'answers': {'scope': 'Yes'}})
    resumed = await kernel.claim('resume-original-task', run_types=('supervisor',))
    assert str(resumed['task_id']) == str(tid) and resumed['input']['reason'] == ('dependency_update' if waiting else 'answers')


async def test_consult_reads_current_sealed_scripts_without_dispatching_work(
        kernel, sim, dispatcher, fake_harness, kernel_settings, tmp_path, monkeypatch):
    import hashlib
    import json
    import os
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from psycopg.types.json import Jsonb
    from uuid import uuid4
    from assistant_kernel.core.executors.common import write_document
    from .test_delivery_executors import write_candidate
    from .test_scoped_tools_core import payload

    tid = (await kernel.receive('p1', role='pm', text='Prepare the gateway scripts'))['task_id']
    fake_harness.script('supervisor', propose('requirements'))
    await settle(dispatcher)
    original_turn = fake_harness.run_turn

    async def consult(request):
        assert request.scope_context['KERNEL_SCOPE_TASK_ID'] == str(tid)
        assert 'read_task_candidate' in request.scoped_tools
        config = {'invocation_id': request.invocation_id, 'scope_context': request.scope_context,
                  'scoped_tools': list(request.scoped_tools),
                  'control_environment': {'ASSISTANT_DATA_ROOT': str(kernel_settings.data_root),
                                          'POSTGRES_DB': kernel_settings.postgres_database},
                  'receipt_path': str(tmp_path / 'consult-receipt.json')}
        raw = json.dumps(config).encode()
        private = tmp_path / 'consult-mcp.json'
        private.write_bytes(raw)
        env = {**os.environ, 'KERNEL_MCP_CONFIG_PATH': str(private),
               'KERNEL_MCP_CONFIG_SHA256': hashlib.sha256(raw).hexdigest()}
        server = StdioServerParameters(command=sys.executable, args=['-m', 'assistant_kernel.core.tools'], env=env)
        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            await session.call_tool('get_authorized_workspace', {})
            manifest = payload(await session.call_tool('read_task_candidate', {}))
            lines = [f"候选 {manifest['bundle_sha']}"]
            for item in manifest['files']:
                uri = item['target_uri']
                if uri.endswith('.py'):
                    source = payload(await session.call_tool('read_task_candidate', {'target_uri': uri}))
                    assert source['bundle_sha'] == manifest['bundle_sha'] and source['target_uri'] == uri
                    lines.append(f"{uri} {source['text'].splitlines()[0]}")
        fake_harness.script('supervisor', {'reply': '\n'.join(lines)})
        return await original_turn(request)

    monkeypatch.setattr(fake_harness, 'run_turn', consult)

    async def runs():
        async with kernel.db.tx() as c:
            return {tuple(row[key] for key in ('run_id', 'run_type', 'purpose', 'status'))
                    for row in await (await c.execute('SELECT run_id,run_type,purpose,status FROM core.runs '
                                                      'WHERE project_id=%s', ('p1',))).fetchall()}

    versions = [{'gateway/feed.py': '# Receive daily bars'},
                {'gateway/feed.py': '# Receive minute bars', 'gateway/capture.py': '# Save confirmed ticks'}]
    for scripts in versions:
        files = {name: text + '\npass\n' for name, text in scripts.items()}
        digest = write_candidate(kernel_settings, str(tid), files={**files, 'notes.txt': 'Not a script'})
        report = write_document(kernel_settings, 'p1', str(tid), str(uuid4()), 'implementation_report',
                                {'markdown': 'Sealed candidate', 'bundle_sha': digest}, 'pm')
        async with kernel.db.tx() as c:
            await c.execute("UPDATE core.tasks SET documents=jsonb_set(documents,'{implementation_report}',%s) "
                            'WHERE task_id=%s', (Jsonb({**report, 'bundle_sha': digest}), tid))
        before = await sim.task(tid)
        card = await sim.item('p1', tid)
        baseline = await runs()
        await kernel.receive('p1', role='supervisor', text=f'请列出当前候选 {digest} 的所有脚本、路径和首行注释。')
        await settle(dispatcher)
        answer = (await sim.outbound('p1'))[-1]['body']['text'].splitlines()
        assert answer[0] == f'候选 {digest}'
        assert sorted(answer[1:]) == sorted(f'workspace://project/{name} {text}' for name, text in scripts.items())
        new_run, = await runs() - baseline
        assert new_run[1:] == ('supervisor', 'consult', 'succeeded')
        after = await sim.task(tid)
        for key in ('stage', 'state', 'state_revision', 'documents'):
            assert after[key] == before[key]
        assert (await sim.item('p1', tid))['item_id'] == card['item_id']
        await sim.assert_consistent()
