"""Phase 2c: PM and Supervisor both run through their real executors against a scripted model."""
from __future__ import annotations

import pytest

from assistant_kernel.core.dispatch import Dispatcher
from assistant_kernel.core.executors import build_executors

from .test_dispatch import settle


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
