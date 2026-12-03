"""Phase 3: the gateway against a fake Discord transport."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from assistant_kernel.core.gateway.config import GatewayConfig, ProjectChannels
from assistant_kernel.core import i18n
from assistant_kernel.core.gateway.service import GatewayService

STALE_REPLY = i18n.t("gw.stale")

from .sim import next_step, pm, relay

PM_CH, SUP_CH, USER = "100", "200", "u1"


class FakeTransport:
    def __init__(self):
        self.messages: dict[str, dict] = {}
        self.order: list[str] = []

    async def send(self, channel_id, text, buttons=(), attachment=None):
        message_id = str(len(self.order) + 1)
        self.messages[message_id] = {"channel": channel_id, "text": text, "buttons": list(buttons),
                                     "attachment": attachment}
        self.order.append(message_id)
        return message_id

    async def edit(self, channel_id, message_id, text, buttons=()):
        self.messages[message_id].update(text=self.messages[message_id]["text"] + "\n\n" + text, buttons=list(buttons))

    def link(self, channel_id, message_id=None):
        return f"https://discord/{channel_id}/{message_id}" if message_id else f"https://discord/{channel_id}"

    def in_channel(self, channel):
        return [self.messages[m] for m in self.order if self.messages[m]["channel"] == channel]

    def last_card(self):
        return next(m for m in reversed([self.messages[i] for i in self.order])
                    if m["channel"] == SUP_CH and m["buttons"])


@pytest.fixture
def gateway(kernel):
    config = GatewayConfig(guild_id="g", allowed_user_ids=frozenset({USER}),
                           projects={"p1": ProjectChannels("p1", PM_CH, SUP_CH)})
    return GatewayService(kernel, config, FakeTransport())


async def say(gateway, text, channel=PM_CH, message_id="m1", user=USER):
    return await gateway.on_message(channel_id=channel, user_id=user, message_id=message_id, text=text)


async def click(gateway, button_label, interaction="i1"):
    card = gateway.transport.last_card()
    custom_id = next(b["custom_id"] for b in card["buttons"] if b["label"].startswith(button_label))
    return await gateway.on_button(channel_id=SUP_CH, user_id=USER, interaction_id=interaction, custom_id=custom_id)


async def test_next_step_card_round_trip(gateway, sim):
    received = await say(gateway, "做个日报工具")
    sim.script("supervisor:evaluate", next_step("requirements", "梳理日报需求"))
    await sim.drain()
    await gateway.sync_cards()
    card = gateway.transport.last_card()
    assert "梳理日报需求" in card["text"] and [b["label"] for b in card["buttons"]] == ["Go", "Change…", "Stop task"]
    assert gateway.transport.in_channel(PM_CH)[-1]["text"].startswith("📌")
    reply = await click(gateway, "Go")
    assert reply.text == "Confirmed — the PM turn is queued."
    assert (await sim.task(received["task_id"]))["state"] == "pm"
    assert "梳理日报需求" in gateway.transport.messages["1"]["text"]
    assert "queued" in gateway.transport.messages["1"]["text"] and not gateway.transport.messages["1"]["buttons"]
    await gateway.deliver_outbox()
    assert "梳理日报需求" in gateway.transport.in_channel(PM_CH)[-1]["text"]
    assert await gateway.deliver_outbox() == 0


async def test_questions_are_answered_in_a_prefilled_modal(gateway, sim, kernel):
    received = await say(gateway, "做个日报工具")
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.drain()
    await gateway.sync_cards()
    await click(gateway, "Go")
    sim.script("pm_turn", pm("needs_input", questions=[{"id": "q1", "text": "给谁看？"}]))
    sim.script("supervisor:evaluate", {**relay("q1"), "suggested": {"q1": {"answer": "团队", "basis": "原话"}}})
    await sim.drain()
    await gateway.sync_cards()
    modal = (await click(gateway, "Answer")).modal
    assert modal["fields"][0]["default"] == "团队"
    reply = await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="i2",
                                   custom_id=modal["custom_id"], values={"c_q1": "团队和老板"})
    assert reply.text == "Answers submitted."
    run = await kernel.claim("w1")
    assert run["input"]["answers"] == {"c_q1": "团队和老板"}


async def test_upgrade_refreshes_open_external_wait_once(gateway, sim, monkeypatch):
    from unittest.mock import AsyncMock

    await say(gateway, "Wait for the deployment metadata.")
    sim.script("supervisor:evaluate", {"decision": "wait_for_receipt", "condition": "Runtime mount missing"})
    await sim.drain()
    await gateway.sync_cards()
    card = await gateway.kernel.card("p1")
    shown, = card["display"]["messages"].values()
    shown.pop("receipt_view")
    await gateway.kernel.set_card_display(card["interaction_id"], card["display"])
    refresh = AsyncMock()
    monkeypatch.setattr(gateway.transport, "refresh_card", refresh, raising=False)
    await gateway.sync_cards()
    await gateway.sync_cards()
    refresh.assert_awaited_once()
    button, stop = refresh.await_args.args[2]["buttons"]
    assert button["label"] == i18n.t("card.provide_receipt") and stop["label"] == "Stop task"




@pytest.mark.parametrize("old_form", [False, True])
async def test_external_wait_submission_is_visible_after_late_ack(gateway, sim, old_form):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import discord
    from assistant_kernel.core.gateway.discord_app import CoreModal

    received = await say(gateway, "Verify the live callbacks and read-only positions.")
    condition = "The executor cannot see the deployment path or runtime identity."
    sim.script("supervisor:evaluate", {"decision": "wait_for_receipt", "receipt_kind": "external",
                                      "condition": condition})
    await sim.drain()
    await gateway.sync_cards()
    card = gateway.transport.last_card()
    assert [b["label"] for b in card["buttons"]] == [i18n.t("card.provide_receipt"), "Stop task"]
    assert condition in card["text"] and "optional" not in card["text"]
    item_id = card["buttons"][0]["custom_id"].split(":")[1]
    # An old Answer button must still open a usable form.
    spec = (await gateway.on_button(channel_id=SUP_CH, user_id=USER, interaction_id="open",
                                    custom_id=f"core:{item_id}:answer:0")).modal
    assert spec["title"] == i18n.t("card.provide_receipt")
    blank = await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="blank",
                                  custom_id=spec["custom_id"], values={"text": " "})
    assert i18n.t("gw.receipt_empty") in blank.text
    assert (await sim.task(received["task_id"]))["state"] == "awaiting_user"

    if old_form:
        spec = {"custom_id": f"coremodal:{item_id}:answer:0", "title": "Answer",
                "fields": [{"id": "receipt_run", "label": "Receipt", "required": False}]}
    evidence = "The host checked the path and readable file metadata for this container."
    modal = CoreModal(SimpleNamespace(service=gateway), spec)
    next(iter(modal.inputs.values()))._value = evidence
    expired = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"),
                               {"code": 10062, "message": "Unknown interaction"})
    interaction = SimpleNamespace(id=9001, channel_id=SUP_CH, created_at=discord.utils.utcnow(),
                                  user=SimpleNamespace(id=USER, send=AsyncMock()),
                                  response=SimpleNamespace(defer=AsyncMock(side_effect=expired)),
                                  followup=SimpleNamespace(send=AsyncMock(side_effect=expired if old_form else None)))
    await modal.on_submit(interaction)
    interaction.followup.send.assert_awaited_once_with(i18n.t("done.external_receipt"), ephemeral=True)
    if old_form:
        assert interaction.user.send.await_args.args[0] == i18n.t("done.external_receipt")
    else:
        interaction.user.send.assert_not_awaited()
    assert i18n.t("done.external_receipt") in await gateway.kernel.card_item_status(pid="p1", item_id=item_id)
    assert (await sim.task(received["task_id"]))["state"] == "supervising"
    await gateway.sync_cards()
    assert i18n.t("done.external_receipt") in card["text"] and not card["buttons"]
    run = await gateway.kernel.claim("worker")
    assert run["input"]["reason"] == "revise" and run["input"]["text"] == evidence
    assert run["input"]["unanswered"] == [condition]
    await gateway.deliver_outbox()
    assert any(i18n.t("done.external_receipt") in msg["text"] for msg in gateway.transport.in_channel(SUP_CH))



async def test_questions_can_be_answered_with_other_thoughts(gateway, sim):
    received = await say(gateway, "写今天测试的三条要点")
    sim.script("supervisor:evaluate", {"decision": "ask_user", "message": "缺内容",
                                       "questions": [{"id": "c1", "text": "三条要点是什么？"}]})
    await sim.drain()
    await gateway.sync_cards()
    assert [b["label"] for b in gateway.transport.last_card()["buttons"]] == ["Answer", "Other thoughts…", "Stop task"]
    modal = (await click(gateway, "Other thoughts")).modal
    assert modal["title"] == "Other thoughts"
    reply = await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="i2", custom_id=modal["custom_id"],
                                   values={"text": "我也不清楚，你帮我查记录"})
    assert reply.text.startswith("Your thoughts went to the Supervisor")
    run = await gateway.kernel.claim("w1")
    assert run["input"]["reason"] == "revise" and run["input"]["unanswered"] == ["三条要点是什么？"]
    assert (await sim.task(received["task_id"]))["state"] == "supervising"


async def test_many_questions_use_pages_and_drafts(gateway, sim, kernel):
    await say(gateway, "大任务")
    questions = [{"id": f"s{i}", "text": f"问题{i}"} for i in range(7)]
    sim.script("supervisor:evaluate", {"decision": "ask_user", "message": "要问几件事", "questions": questions})
    await sim.drain()
    await gateway.sync_cards()
    card = gateway.transport.last_card()
    assert [b["label"] for b in card["buttons"]] == ["Answer 1-5", "Answer 6-7", "Other thoughts…", "Stop task"]
    first = (await click(gateway, "Answer 1-5")).modal
    reply = await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="i2", custom_id=first["custom_id"],
                                   values={f"s{i}": f"答{i}" for i in range(5)})
    assert reply.text.startswith("This page is saved")
    second = (await click(gateway, "Answer 6-7", interaction="i3")).modal
    reply = await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="i4", custom_id=second["custom_id"],
                                   values={"s5": "答5", "s6": "答6"})
    assert reply.text == "Answers submitted."
    run = await kernel.claim("w1")
    assert run["input"]["answers"] == {f"s{i}": f"答{i}" for i in range(7)}
    await gateway.deliver_outbox()
    receipt = gateway.transport.in_channel(SUP_CH)[-1]["text"]
    assert all(f"答{i}" in receipt for i in range(7))


async def test_stale_click_and_revise(gateway, sim):
    received = await say(gateway, "做日报")
    sim.script("supervisor:evaluate", next_step("requirements", "日报"))
    await sim.drain()
    await gateway.sync_cards()
    old = gateway.transport.last_card()
    await say(gateway, "改成周报", message_id="m2")
    sim.script("supervisor:review_input", {"decision": "upgrade", "item": next_step("requirements", "周报")})
    await sim.drain()
    await gateway.sync_cards()
    assert "Replaced by a newer card" in old["text"] and "日报" in old["text"]
    reply = await gateway.on_button(channel_id=SUP_CH, user_id=USER, interaction_id="i9",
                                    custom_id=old["buttons"][0]["custom_id"] if old["buttons"] else "core:x:execute")
    assert reply.text == STALE_REPLY
    modal = (await click(gateway, "Change")).modal
    reply = await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="i10",
                                   custom_id=modal["custom_id"], values={"text": "只要周五的"})
    assert reply.text.startswith("Your thoughts went to the Supervisor")
    assert (await sim.task(received["task_id"]))["state"] == "supervising"


async def test_outbox_reaches_the_right_channel(gateway, sim):
    await say(gateway, "做日报")
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.drain()
    await say(gateway, "进展如何？", channel=SUP_CH, message_id="m2")
    sim.script("supervisor:consult", {"reply": "在等你确认"})
    await sim.drain()
    assert await gateway.deliver_outbox() == 1
    assert gateway.transport.in_channel(SUP_CH)[-1]["text"] == "在等你确认"
    assert await gateway.deliver_outbox() == 0


async def test_strangers_and_unknown_channels_are_ignored(gateway, kernel):
    assert await say(gateway, "hi", user="intruder") is None
    assert await say(gateway, "hi", channel="999") is None
    assert await kernel.active_task("p1") is None


async def test_reminders_after_one_hour_once(gateway, sim):
    await say(gateway, "做日报")
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.drain()
    await gateway.sync_cards()
    later = datetime.now(timezone.utc) + timedelta(hours=1, minutes=1)
    await gateway.remind(now=later)
    await gateway.remind(now=later)
    reminders = [m for m in gateway.transport.messages.values() if m["text"].startswith("⏰")]
    assert len(reminders) == 2          # one in each channel, sent once


async def test_text_commands_in_shared_bot_mode(gateway, sim):
    await say(gateway, "做日报工具")
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.drain()
    assert (await say(gateway, "/status", message_id="m2"))["command"] == "/status"
    assert "做日报工具" in gateway.transport.in_channel(PM_CH)[-1]["text"]
    await say(gateway, "/cancel", message_id="m3")
    assert "/cancel confirm" in gateway.transport.in_channel(PM_CH)[-1]["text"]
    await say(gateway, "/cancel confirm", message_id="m4")
    assert gateway.transport.in_channel(PM_CH)[-1]["text"].startswith("Task cancelled")


async def test_evolve_command_queues_one_review(gateway, sim):
    assert (await say(gateway, "/evolve", channel=SUP_CH))["command"] == "/evolve"
    await say(gateway, "/evolve", channel=SUP_CH)                       # same Discord message: no duplicate
    assert "A review is scheduled" in gateway.transport.in_channel(SUP_CH)[-1]["text"]
    task = await gateway.kernel.active_task("p1")
    assert task["kind"] == "evolution" and task["state"] == "pm" and task["origin"] == "user"


async def test_cancel_rechecks_publishing_after_stale_channel_read(gateway, kernel, sim, monkeypatch):
    from .test_scenarios import review_ready, reviewed_result
    task_id = await review_ready(kernel, sim)
    sim.script("pm_turn", reviewed_result(await sim.task(task_id)))
    sim.script("supervisor:evaluate", next_step("release"))
    await sim.drain()
    stale = await sim.task(task_id)
    await kernel.act("p1", (await sim.item("p1"))["item_id"], "approve")
    async def old_read(*args): return stale
    monkeypatch.setattr(kernel, "active_task", old_read)
    text = await gateway.cancel_active(PM_CH, USER)
    assert "cannot be cancelled midway" in text
    assert (await sim.task(task_id))["state"] == "publishing"
    assert (await kernel.cancel_task(task_id))["state"] == "publishing"
    await sim.assert_consistent()


async def test_status_and_cancel_commands(gateway, sim):
    await say(gateway, "做日报工具")
    sim.script("supervisor:evaluate", next_step("requirements"))
    await sim.drain()
    await gateway.sync_cards()
    assert "做日报工具" in await gateway.status_text(PM_CH)
    assert "Open cards" in await gateway.pending_text(SUP_CH)
    assert (await gateway.cancel_active(PM_CH, USER)).startswith("Task cancelled")
    card = gateway.transport.messages["1"]
    assert "no longer actionable" in card["text"] and not card["buttons"]     # the cancelled task's card is retired


async def test_long_instruction_receipt_and_duplicate_action(gateway, sim):
    instruction = "Verify the approved input. " * 180
    await say(gateway, "Research a report")
    sim.script("supervisor:evaluate", next_step("requirements", instruction))
    await sim.drain()
    await gateway.sync_cards()
    old = gateway.transport.last_card()
    old_attachment = old["attachment"]
    item_id = old["buttons"][0]["custom_id"].split(":")[1]
    await click(gateway, "Go", interaction="long-go")
    assert old["attachment"] == old_attachment and instruction in old_attachment
    assert await gateway.kernel.act("p1", item_id, "execute", external_event_id="click:long-go") == {"action": "duplicate"}
    assert await gateway.deliver_outbox() == 1
    receipt = gateway.transport.in_channel(PM_CH)[-1]
    assert instruction in receipt["attachment"]
    assert "https://discord/200/1" in receipt["attachment"]
    assert len(receipt["text"]) <= 1900
    assert await gateway.deliver_outbox() == 0


async def test_response_history_redacts_credentials(gateway, sim):
    await say(gateway, "Configure a service")
    sim.script("supervisor:evaluate", {"decision": "ask_user", "message": "Access details",
        "questions": [{"id": "key", "text": "Service key", "credential": {"key": "test_key"}},
                      {"id": "region", "text": "Region"}]})
    await sim.drain()
    await gateway.sync_cards()
    modal = (await click(gateway, "Answer")).modal
    await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id="secret-answer",
        custom_id=modal["custom_id"], values={"key": "private-test-value", "region": "local"})
    await gateway.deliver_outbox()
    receipt = gateway.transport.in_channel(SUP_CH)[-1]["text"]
    assert "private-test-value" not in receipt
    assert "Credential provided" in receipt and "local" in receipt


async def test_saved_credential_form_rechecks_project_item_and_store(gateway, sim, monkeypatch):
    from unittest.mock import AsyncMock
    from assistant_kernel.core import credentials
    from assistant_kernel.core.cards import StaleItem

    vault = gateway.kernel.settings.data_root / "vaults" / "p1"
    value = {"api_key": "fixture-key", "api_secret": "fixture-private-sentinel"}
    credentials.put(vault, "sample_account", value)
    await say(gateway, "Use the existing project account")
    sim.script("supervisor:evaluate", {"decision": "ask_user", "message": "Access details",
               "questions": [{"id": "key", "text": "Account", "credential": {"key": "sample_account"}}]})
    await sim.drain()
    await gateway.sync_cards()
    with monkeypatch.context() as scoped:
        scoped.setattr(gateway, "_item", AsyncMock(side_effect=AssertionError("database read on warm open")))
        modal = (await click(gateway, "Answer")).modal
    assert modal["fields"][0]["default"] == "@saved"
    assert "fixture-private-sentinel" not in str(modal)
    item = modal["custom_id"].split(":")[1]
    submit = dict(channel_id=SUP_CH, user_id=USER, custom_id=modal["custom_id"], values={"key": "@saved"})
    credentials.delete(vault, "sample_account")
    assert "no longer available" in (await gateway.on_modal(interaction_id="removed", **submit)).text
    assert credentials.get(vault, "sample_account") is None
    credentials.put(vault, "sample_account", value)
    assert (await gateway.on_modal(interaction_id="accepted", **submit)).text == "Answers submitted."
    assert credentials.get(vault, "sample_account")["value"] == value
    with pytest.raises(StaleItem):
        await gateway.kernel.act("p1", item, "answer_page", {"answers": {"key": "late-value"}})
    run = await gateway.kernel.claim("w1")
    assert run["input"]["answers"]["key"].startswith("(saved as project credential sample_account;")
    assert "fixture-private-sentinel" not in str(run["input"])
    assert credentials.get(vault, "sample_account")["value"] == value

async def test_edit_clear_and_reopen_before_optional_last_page(gateway, sim, kernel):
    await say(gateway, "Collect preferences")
    questions = [{"id": f"s{i}", "text": f"Choice {i}", "required": i == 0,
                  "options": ["base", "new"], "recommended": "base"} for i in range(6)]
    sim.script("supervisor:evaluate", {"decision": "ask_user", "message": "Preferences", "questions": questions})
    await sim.drain()
    await gateway.sync_cards()
    live_card = await kernel.card("p1")
    target = live_card["items"][0]["target"]["id"]
    await kernel.save_draft("p1", target, {"s5": "previous draft", "unrelated": "another revision"})
    first = (await click(gateway, "Answer 1-5")).modal
    assert all(f["default"] == "base" and f["paragraph"] for f in first["fields"])
    async def send(form, event, answers):
        return await gateway.on_modal(channel_id=SUP_CH, user_id=USER, interaction_id=event,
                                      custom_id=form["custom_id"], values=answers)
    edited = {f"s{i}": "base" for i in range(5)}
    edited.update(s0="My revised answer", s1="")
    assert (await send(first, "edited-page", edited)).text.startswith("This page is saved")
    assert await kernel.claim("should-wait") is None
    again = (await click(gateway, "Answer 1-5", interaction="reopen")).modal
    assert [f["default"] for f in again["fields"]][:2] == ["My revised answer", ""]
    last = (await click(gateway, "Answer 6-6", interaction="last")).modal
    assert last["fields"][0]["default"] == "previous draft"
    assert (await send(last, "finish", {"s5": "base"})).text == "Answers submitted."
    run = await kernel.claim("worker")
    assert run["input"]["answers"] == {**edited, "s5": "base"}

def test_long_suggestion_requires_explicit_edit():
    item = {"content": {"suggested": {}}}
    field = GatewayService._field({"id": "q", "text": "Your answer?", "recommended": "x" * 4001}, {}, item)
    assert field["default"] == "" and "4,000" in field["placeholder"]
