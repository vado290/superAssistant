"""Offline checks of the Discord layer: buttons route by custom_id, modals carry pre-filled answers."""
from __future__ import annotations

import re

from assistant_kernel.core.gateway.config import GatewayConfig, ProjectChannels
from assistant_kernel.core.gateway.discord_app import CoreButton, CoreDiscordClient, CoreModal, DiscordTransport

ITEM = "0f8c1b2e-1111-4222-8333-944455556666"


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


async def test_answer_reconnects_only_before_sending(monkeypatch):
    import asyncio
    import aiohttp
    import pytest
    from unittest.mock import AsyncMock
    from assistant_kernel.core.gateway.discord_app import AnswerConnector, _answer_deadline

    connect = AsyncMock(side_effect=[asyncio.TimeoutError(), "connected"])
    monkeypatch.setattr(aiohttp.TCPConnector, "connect", connect)
    async with AnswerConnector() as connector:
        marker = _answer_deadline.set(asyncio.get_running_loop().time() + 2)
        try:
            assert await connector.connect(None, [], None) == "connected"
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


async def test_public_fixture_prefills_the_discord_input_only_for_matching_requests():
    from assistant_kernel.core.gateway.service import GatewayService

    for product in ("USDM", "STOCKS"):
        literal = "PUBLIC-FIXTURE-" + product
        key = "design_public_test_" + product.lower()
        text = f"请原样填入公开测试字符串 {literal}，用于验证条目。"
        for field_key, question, expected in (
            (key, text, literal),
            ("account_api_key", text, None),
            (key, "请输入凭据", None),
            (key, text.replace(literal, literal + "-OTHER"), None),
        ):
            q = {"id": "q1", "text": question, "credential": {"key": field_key},
                 "suggested_answer": "ignored-suggestion"}
            field = GatewayService._field(q, {"q1": "ignored-draft"}, {})
            modal = CoreModal(None, {"custom_id": "public-fixture-test", "title": "Answer", "fields": [field]})
            assert modal.inputs["q1"].to_component_dict().get("value") == expected
