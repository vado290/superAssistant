from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from assistant_kernel.core.executors.common import write_document
from assistant_kernel.core.gateway import card_details, render, run_activity
from assistant_kernel.core.gateway.config import GatewayConfig, ProjectChannels
from assistant_kernel.core.gateway.discord_app import CoreDiscordClient

TASK = 'aaaabbbb-1111-4222-8333-444455556666'


def test_pinned_revision_and_compact_display(kernel_settings):
    original = '## 6. 验收标准\n- A1：原版。\n  继续。\n- A7：七。\n## 7. Notes\nsee A1'
    def store(md):
        return write_document(kernel_settings, 'p1', TASK, TASK, 'task_contract', {'markdown': md}, 'pm')['sha256']
    sha = store(original)
    store(original.replace('原版', '新版'))
    item = dict(item_id=TASK, kind='next_step', target={'kind':'task','id':TASK}, content={
        'target_stage':'design', 'instruction':'full instruction', 'approve':['requirements'], 'doc_shas':{'requirements':sha}})
    body = render.render_item(item)
    assert sha[:12] not in body['text'] and 'full instruction' not in body['text']
    assert card_details.contract_sha(item) == sha
    assert len(body['buttons']) == 5
    md = card_details.read_contract(kernel_settings, 'p1', item)
    assert md == original and card_details.clauses(md) == {'A1':'- A1：原版。\n  继续。','A7':'- A7：七。'}
    with pytest.raises(ValueError):
        card_details.read_contract(kernel_settings, 'p2', item)


async def test_private_detail_checks_identity_and_role_first():
    kernel = AsyncMock()
    client = CoreDiscordClient(kernel, GatewayConfig('1', frozenset({'4'}), {'p1':ProjectChannels('p1','2','3')}))
    try:
        for guild, channel, user in ((9,3,4),(1,2,4),(1,3,5)):
            click = SimpleNamespace(guild_id=guild, channel_id=channel, user=SimpleNamespace(id=user), response=AsyncMock(), followup=AsyncMock())
            await client.show_detail(click, TASK, 'contract')
            assert click.followup.send.await_args.kwargs['ephemeral']
        kernel.card.assert_not_awaited()
        kernel.act.assert_not_awaited()
    finally:
        await client.close()


def test_child_result_exposes_only_status():
    event = {'type':'item.completed', 'item':{'type':'collab_tool_call','tool':'wait', 'agents_states':{'private-id':{'status':'completed','message':'private'}}}}
    assert run_activity.event_label(event) == '等待子代理 · 结束（1 个完成）'


async def test_progress_edits_same_message_and_finishes(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import Mock
    kernel = AsyncMock()
    client = CoreDiscordClient(kernel, GatewayConfig('1', frozenset(), {'p1':ProjectChannels('p1','2','3')}))
    channel = SimpleNamespace(id=2, guild=SimpleNamespace(id=1), send=AsyncMock())
    message = SimpleNamespace(channel=channel, edit=AsyncMock())
    channel.send.return_value = message
    monkeypatch.setattr(client, 'get_channel', Mock(return_value=channel))
    now = datetime.now(timezone.utc)
    row = dict(project_id='p1', run_id=TASK, attempt=1, status='running', task_state='pm', run_type='pm_turn', started_at=now, ended_at=None)
    monkeypatch.setattr(run_activity, 'rows', AsyncMock(return_value=[row]))
    monkeypatch.setattr(run_activity, 'trace_tail', lambda *args: ['搜索 · 开始'])
    try:
        await client._sync_activity()
        assert channel.send.await_args.kwargs['view'].children[0].custom_id == f'core:{TASK}:activity'
        kernel.card.return_value = {"items": [{"kind": "next_step", "target": {"kind": "task", "id": TASK}}]}
        row.update(status='succeeded', task_state='awaiting_user', task_id=TASK, ended_at=now)
        await client._sync_activity()
        channel.send.assert_awaited_once()
        assert '<#3>' in message.edit.await_args.kwargs['content']
        assert TASK[:8] not in message.edit.await_args.kwargs['content']
        assert '搜索 · 开始' not in message.edit.await_args.kwargs['content']
        assert not client.activity_messages
    finally:
        await client.close()


async def test_activity_refresh_edits_private_snapshot(monkeypatch):
    kernel = AsyncMock()
    client = CoreDiscordClient(kernel, GatewayConfig('1', frozenset({'4'}), {'p1': ProjectChannels('p1','2','3')}))
    click = SimpleNamespace(guild_id=1, channel_id=2, user=SimpleNamespace(id=4), response=AsyncMock(),
                            followup=AsyncMock(), edit_original_response=AsyncMock(),
                            message=SimpleNamespace(flags=SimpleNamespace(ephemeral=True)))
    history = AsyncMock(side_effect=['搜索 · 开始', '搜索 · 结束', '工具调用 · 开始'])
    monkeypatch.setattr(run_activity, 'detail_text', history)
    try:
        await client.handle_button(click, f'core:{TASK}:activity')
        opened = click.followup.send.await_args
        assert opened.kwargs['ephemeral'] and '查询时间 <t:' in opened.args[0]
        refresh = opened.kwargs['view'].children[0].custom_id
        assert refresh == f'core:{TASK}:activity_refresh'
        for expected in ('搜索 · 结束', '工具调用 · 开始'):
            await client.handle_button(click, refresh)
            click.response.defer.assert_awaited_with(thinking=False)
            edited = click.edit_original_response.await_args.kwargs
            assert expected in edited['content'] and '查询时间 <t:' in edited['content']
            assert edited['view'].children[0].custom_id == refresh
        assert history.await_count == 3
        history.assert_awaited_with(kernel, 'p1', TASK)
        click.followup.send.assert_awaited_once()
        kernel.act.assert_not_awaited()
    finally:
        await client.close()


@pytest.mark.parametrize('channel,private', [(3, True), (2, False)])
async def test_activity_refresh_rejects_wrong_context(monkeypatch, channel, private):
    client = CoreDiscordClient(AsyncMock(), GatewayConfig('1', frozenset({'4'}), {'p1': ProjectChannels('p1','2','3')}))
    history = AsyncMock()
    monkeypatch.setattr(run_activity, 'detail_text', history)
    click = SimpleNamespace(guild_id=1, channel_id=channel, user=SimpleNamespace(id=4), response=AsyncMock(),
                            followup=AsyncMock(), edit_original_response=AsyncMock(),
                            message=SimpleNamespace(flags=SimpleNamespace(ephemeral=private)))
    try:
        await client.handle_button(click, f'core:{TASK}:activity_refresh')
        history.assert_not_awaited()
        if not private:
            click.edit_original_response.assert_not_awaited()
            assert click.response.send_message.await_args.kwargs['ephemeral']
    finally:
        await client.close()


async def test_open_design_returns_pinned_revision_privately(kernel_settings):
    kernel = AsyncMock()
    kernel.settings = kernel_settings
    project = 'p1'
    old = '## 7. 接口\n' + '送审设计内容。' * 400
    def store(text):
        return write_document(kernel_settings, project, TASK, TASK, 'solution_design',
                              {'markdown': text}, 'pm')['sha256']
    sha = store(old)
    latest = store('更新后的设计')
    item = dict(item_id=TASK, kind='next_step', target={'kind':'task','id':TASK}, content={
        'target_stage':'build', 'instruction':'实施', 'approve':['design'], 'doc_shas':{'design':sha},
        'display_design_sha':latest})
    body = render.render_item(item)
    button = next(b for b in body['buttons'] if b['label'] == '查看设计文档')
    assert sha[:12] not in body['text'] and old not in body['text']
    assert card_details.design_sha(item) == sha
    kernel.card.return_value = {'items':[item]}
    client = CoreDiscordClient(kernel, GatewayConfig('1', frozenset({'4'}), {project:ProjectChannels(project,'2','3')}))
    click = SimpleNamespace(guild_id=1, channel_id=3, user=SimpleNamespace(id=4), response=AsyncMock(), followup=AsyncMock())
    try:
        await client.handle_button(click, button['custom_id'])
        args = click.followup.send.await_args
        assert args.kwargs['ephemeral'] and sha[:12] in args.args[0]
        attachment = args.kwargs['file']
        assert attachment.filename == 'solution-design.md' and attachment.fp.read().decode().endswith(old)
        attachment.close()
        kernel.card.reset_mock()
        click.channel_id = 2
        await client.handle_button(click, button['custom_id'])
        kernel.card.assert_not_awaited()
        assert 'file' not in click.followup.send.await_args.kwargs
        kernel.act.assert_not_awaited()
        item['content']['doc_shas'] = {}
        assert card_details.read_design(kernel_settings, project, item) == '更新后的设计'
        with pytest.raises(ValueError):
            card_details.read_design(kernel_settings, 'p2', item)
        del item['content']['display_design_sha']
        assert button not in render.render_item(item)['buttons']
    finally:
        await client.close()


def test_legacy_card_recovers_only_cited_design_revision(kernel_settings):
    design = '## 7. 接口\n历史送审设计。'
    stored = write_document(kernel_settings, 'p1', TASK, TASK, 'solution_design',
                             {'markdown': design}, 'pm')
    item = dict(item_id=TASK, kind='next_step', target={'kind': 'task', 'id': TASK}, content={
        'target_stage': 'build', 'instruction': f'依据设计 {stored["sha256"][:12]} 第 7 节继续。',
        'approve': [], 'doc_shas': {},
    })
    task = {'task_id': TASK}
    recovered = card_details.with_recovered_design(kernel_settings, 'p1', item, task)
    assert card_details.design_sha(recovered) == stored['sha256']
    assert any(button['label'] == '查看设计文档' for button in render.render_item(recovered)['buttons'])


def test_legacy_card_without_unique_citation_keeps_design_button_hidden(kernel_settings, monkeypatch):
    item = dict(item_id=TASK, kind='next_step', target={'kind': 'task', 'id': TASK}, content={
        'target_stage': 'build', 'instruction': '依据现有设计继续。', 'approve': [], 'doc_shas': {},
    })
    monkeypatch.setattr(card_details, '_submitted_revision_shas', lambda *args: ['a' * 64, 'b' * 64])
    recovered = card_details.with_recovered_design(kernel_settings, 'p1', item, {'task_id': TASK})
    assert card_details.design_sha(recovered) is None
    assert all(button['label'] != '查看设计文档' for button in render.render_item(recovered)['buttons'])
