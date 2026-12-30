"""Offline checks of the Discord layer: buttons route by custom_id, modals carry pre-filled answers."""
from __future__ import annotations

import re

from assistant_kernel.core.gateway.config import GatewayConfig, ProjectChannels
from assistant_kernel.core.gateway.discord_app import CoreButton, CoreDiscordClient, CoreModal, DiscordTransport

ITEM = "0f8c1b2e-1111-4222-8333-944455556666"


async def test_message_passes_reply_reference_only_for_actual_replies(kernel):
    import discord
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    client = CoreDiscordClient(kernel, GatewayConfig("1", frozenset({"4"}), {"p1":ProjectChannels("p1","2","3")}))
    client.service.on_message = AsyncMock()
    message = SimpleNamespace(guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=3),
        author=SimpleNamespace(id=4,bot=False), content="Paris", attachments=[], id=10,
        reference=SimpleNamespace(message_id=8, channel_id=3, guild_id=1), type=discord.MessageType.reply)
    try:
        await client.on_message(message)
        assert client.service.on_message.await_args.kwargs["reference"] == {
            "message_id":"8","channel_id":"3","guild_id":"1"}
        message.type = discord.MessageType.default
        await client.on_message(message)
        assert client.service.on_message.await_args.kwargs["reference"] is None
    finally:
        await client.close()


async def test_buttons_and_modals_build_offline(kernel):
    client = CoreDiscordClient(kernel, GatewayConfig("1", frozenset(), {"p1": ProjectChannels("p1", "2", "3")}))
    view = DiscordTransport._view([{"custom_id": f"core:{ITEM}:execute", "label": "执行", "style": "success"},
                                   {"custom_id": f"core:{ITEM}:answer:1", "label": "回答 6-7", "style": "secondary"}])
    custom_ids = [child.custom_id for child in view.children]
    assert custom_ids == [f"core:{ITEM}:execute", f"core:{ITEM}:answer:1"]
    assert all(re.fullmatch(CoreButton.__discord_ui_compiled_template__, c) for c in custom_ids)
    modal = CoreModal(client, {"custom_id": f"coremodal:{ITEM}:answer:0", "title": "回答问题",
                               "fields": [{"id": "q1", "label": "给谁看？", "required": True, "default": "团队",
                                           "placeholder": "可选：个人 / 团队", "long_text": "给谁看？"}]})
    assert modal.inputs["q1"].default == "团队"
    assert DiscordTransport(client, "1").link("2", "9") == "https://discord.com/channels/1/2/9"
    await client.close()


async def test_retirement_preserves_original_content_and_files():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    attachment = object()
    message = SimpleNamespace(content="Original question and options", attachments=[attachment], edit=AsyncMock())
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
    transport = DiscordTransport(SimpleNamespace(get_channel=lambda _: channel), "1")
    await transport.edit("2", "3", "Status: answered")
    sent = message.edit.call_args.kwargs
    assert sent["content"] == "Original question and options\n\nStatus: answered"
    assert sent["attachments"] == [attachment] and sent["view"] is None


async def test_legacy_pm_slash_commands_in_shared_mode():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    kernel = AsyncMock()
    config = GatewayConfig('1', frozenset({'4'}), {'p1': ProjectChannels('p1', '2', '3')}, shared_bot=True)
    client = CoreDiscordClient(kernel, config)
    interaction = SimpleNamespace(guild_id=1, channel_id=2, id=10, user=SimpleNamespace(id=4),
                                  response=AsyncMock(), followup=AsyncMock())
    try:
        goal = client.tree.get_command('goal')
        assert [(p.name, p.required) for p in goal.parameters] == [('goal', False)]
        kernel.active_task.return_value = None
        kernel.card.return_value = None
        await goal.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        assert 'p1' in interaction.followup.send.await_args.args[0]
        kernel.receive.assert_not_awaited()
        await goal.callback(interaction, 'review the limits')
        kernel.receive.assert_not_awaited()
        assert 'Nothing was changed' in interaction.followup.send.await_args.args[0]
        await client.tree.get_command('new').callback(interaction)
        kernel.create_task.assert_not_awaited()
        modal = interaction.response.send_modal.await_args.args[0]
        modal.goal._value = 'write a report'
        kernel.create_task.return_value = {'task_id': 'task-123'}
        await modal.on_submit(interaction)
        kernel.create_task.assert_awaited_once_with('p1', goal='write a report', origin='user',
            idempotency_key='discord:new:10', source_ref='discord:2:10')
        assert 'task-123' in interaction.followup.send.await_args.args[0]
        interaction.user.id = 5
        await modal.on_submit(interaction)
        await goal.callback(interaction, 'unauthorized')
        assert kernel.create_task.await_count == 1
        kernel.receive.assert_not_awaited()
    finally:
        await client.close()


async def test_deployed_guild_slash_contract():
    from unittest.mock import AsyncMock
    # Schema returned by the Discord guild commands endpoint. /cancel is local-only in shared mode.
    names = 'new goal resume bind_project unbind_project binding whoami help pm pending audit status kernel-status supervisor prompt stage why'.split()
    options = {'goal': [('goal', False)], 'resume': [('run_id', False)], 'audit': [('mode', False)],
               'bind_project': [('project_id', True)], 'unbind_project': [('project_id', True)],
               'supervisor': [('question', False)]}
    client = CoreDiscordClient(AsyncMock(), GatewayConfig('1', frozenset(), shared_bot=True))
    try:
        assert set(names) <= {cmd.name for cmd in client.tree.get_commands()}
        for name in names:
            params = client.tree.get_command(name).parameters
            assert [(p.name, p.required) for p in params] == options.get(name, [])
            assert all(p.type.value == 3 for p in params)
        assert [c.value for c in client.tree.get_command('audit').parameters[0].choices] == ['quick', 'full']
    finally:
        await client.close()


async def test_shared_commands_use_current_project(kernel):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    config = GatewayConfig('1', frozenset({'4'}), {'p1': ProjectChannels('p1', '2', '3'),
                                                    'p2': ProjectChannels('p2', '5', '6')}, shared_bot=True)
    client = CoreDiscordClient(kernel, config)
    interaction = SimpleNamespace(guild_id=1, channel_id=5, id=10, user=SimpleNamespace(id=4),
                                  response=AsyncMock(), followup=AsyncMock())
    async def call(name, *args):
        interaction.followup.reset_mock()
        await client.tree.get_command(name).callback(interaction, *args)
        return interaction.followup.send.await_args.args[0]
    try:
        for name, args, expected in [
            ('binding', [], 'p2'), ('whoami', [], 'pm'), ('pm', [], '<#5>'), ('supervisor', [], '<#6>'),
            ('status', [], 'p2'), ('stage', [], 'p2'), ('why', [], 'No open cards'), ('help', [], '/new'),
            ('prompt', [], 'No next-step'), ('pending', [], 'No open cards'), ('resume', ['old-run'], 'No open cards'),
            ('kernel-status', [], 'No runs'), ('audit', ['quick'], 'Last 7 days'), ('audit', [], 'Changes in the last'),
            ('bind_project', ['p1'], 'made no change'), ('unbind_project', ['p2'], 'made no change'),
        ]:
            assert expected in await call(name, *args), name
        assert '/goal' in await call('help')
        assert '<#6>' in await call('supervisor', 'review the current decision')
        assert any(r['purpose'] == 'consult' for r in await kernel.recent_run_states('p2'))
        assert not await kernel.recent_run_states('p1')
        assert await kernel.active_task('p2') is None
        interaction.user.id = 99
        await client.tree.get_command('kernel-status').callback(interaction)
        interaction.response.send_message.assert_awaited_once()
    finally:
        await client.close()


async def test_answer_reconnects_only_before_sending(monkeypatch):
    import asyncio
    import aiohttp
    import pytest
    from unittest.mock import AsyncMock
    from assistant_kernel.core.gateway.discord_app import AnswerConnector, _answer_deadline

    connect = AsyncMock(side_effect=[asyncio.TimeoutError(), 'connected'])
    monkeypatch.setattr(aiohttp.TCPConnector, 'connect', connect)
    async with AnswerConnector() as connector:
        marker = _answer_deadline.set(asyncio.get_running_loop().time() + 2)
        try:
            assert await connector.connect(None, [], None) == 'connected'
            assert connect.await_count == 2
            _answer_deadline.set(0)
            with pytest.raises(asyncio.TimeoutError):
                await connector.connect(None, [], None)
            assert connect.await_count == 2
        finally:
            _answer_deadline.reset(marker)
        connect.side_effect = asyncio.TimeoutError()
        with pytest.raises(asyncio.TimeoutError):
            await connector.connect(None, [], None)
        assert connect.await_count == 3


async def test_initial_response_keeps_the_deadline_from_before_form_preparation():
    import asyncio
    from unittest.mock import AsyncMock
    from assistant_kernel.core.gateway.discord_app import _answer_deadline, initial_response

    async def send():
        assert _answer_deadline.get() == deadline

    deadline = asyncio.get_running_loop().time() + 1.0
    assert await initial_response(deadline, send)
    assert _answer_deadline.get() is None
    late_send = AsyncMock()
    assert not await initial_response(asyncio.get_running_loop().time() - 1.0, late_send)
    late_send.assert_not_awaited()


async def test_public_fixture_prefills_the_discord_input_only_for_matching_requests():
    from assistant_kernel.core.gateway.service import GatewayService

    for product in ('USDM', 'STOCKS'):
        literal = 'PUBLIC-FIXTURE-' + product
        key = 'design_public_test_' + product.lower()
        text = f'请原样填入公开测试字符串 {literal}，用于验证条目。'
        for field_key, question, expected in (
            (key, text, literal), ('account_api_key', text, None),
            (key, '请输入凭据', None), (key, text.replace(literal, literal + '-OTHER'), None),
        ):
            q = {'id': 'q1', 'text': question, 'credential': {'key': field_key},
                 'suggested_answer': 'ignored-suggestion'}
            field = GatewayService._field(q, {'q1': 'ignored-draft'}, {})
            modal = CoreModal(None, {'custom_id': 'public-fixture-test', 'title': 'Answer', 'fields': [field]})
            assert modal.inputs['q1'].to_component_dict().get('value') == expected


async def test_late_modal_receives_answer_even_when_discord_rejects_ack():
    import discord
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from assistant_kernel.core.gateway.service import Reply

    service = SimpleNamespace(on_modal=AsyncMock(return_value=Reply("Accepted")))
    client = SimpleNamespace(service=service)
    spec = {"custom_id": f"coremodal:{ITEM}:answer:0", "title": "Answer",
            "fields": [{"id": "q1", "label": "Key", "required": True}]}
    modal = CoreModal(client, spec)
    assert modal.custom_id != CoreModal(client, spec).custom_id
    modal.inputs["q1"]._value = "@saved"
    failure = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"),
                               {"code": 10062, "message": "Unknown interaction"})
    interaction = SimpleNamespace(id=14, channel_id=2, created_at=discord.utils.utcnow(),
                                  user=SimpleNamespace(id=7, send=AsyncMock()),
                                  response=SimpleNamespace(defer=AsyncMock(side_effect=failure)),
                                  followup=SimpleNamespace(send=AsyncMock(side_effect=failure)))
    await modal.on_submit(interaction)
    service.on_modal.assert_awaited_once_with(channel_id="2", user_id="7", interaction_id="14",
                                              custom_id=spec["custom_id"], values={"q1": "@saved"})
    interaction.followup.send.assert_awaited_once_with("Accepted", ephemeral=True)
    interaction.user.send.assert_awaited_once()


async def test_expired_click_offers_one_reopen_and_clock_skew_does_not_block_it():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import timedelta
    import discord
    from assistant_kernel.core.gateway.service import Reply

    spec = {"custom_id": f"coremodal:{ITEM}:answer:0", "title": "Answer",
            "fields": [{"id": "q1", "label": "Answer", "required": True}]}
    client = CoreDiscordClient(None, GatewayConfig("1", frozenset({"7"}), {"p": ProjectChannels("p", "1", "2")}))
    client.service.on_button = AsyncMock(return_value=Reply(modal=spec))
    client.service._item = AsyncMock(return_value=({}, {"item_id": ITEM}))
    client.service.transport.send = AsyncMock()
    client.service.on_modal = AsyncMock(return_value=Reply("Accepted"))

    def click(event_id):
        return SimpleNamespace(id=event_id, channel_id=2, user=SimpleNamespace(id=7),
                               created_at=discord.utils.utcnow() - timedelta(seconds=5),
                               response=AsyncMock(), followup=AsyncMock())

    custom_id = f"core:{ITEM}:answer:0"
    try:
        for event_id in (14, 15):
            interaction = click(event_id)
            interaction.response.send_modal.side_effect = discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), {"code": 10062, "message": "Unknown interaction"})
            await client.handle_button(interaction, custom_id)
            interaction.response.send_modal.assert_awaited_once()
        client.service.transport.send.assert_awaited_once()
        reopen_id = client.service.transport.send.await_args.args[2][0]["custom_id"]
        assert reopen_id == custom_id
        fresh = click(16)
        await client.handle_button(fresh, reopen_id)
        fresh.response.send_modal.assert_awaited_once()
        modal = fresh.response.send_modal.await_args.args[0]
        modal.inputs["q1"]._value = "receipt"
        submit = click(17)
        await modal.on_submit(submit)
        submit.response.defer.assert_awaited_once()
        client.service.on_modal.assert_awaited_once_with(channel_id="2", user_id="7", interaction_id="17",
                                                        custom_id=spec["custom_id"], values={"q1": "receipt"})
    finally:
        await client.close()
