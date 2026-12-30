"""Discord wiring for the core gateway: a thin layer over GatewayService (all logic lives there)."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import io
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Literal

import aiohttp
import discord
from discord import app_commands

from assistant_kernel.config import KernelSettings
from assistant_kernel.core import i18n
from assistant_kernel.core.gateway import card_details, render, run_activity
from assistant_kernel.core.gateway.config import GatewayConfig, bot_token, load_gateway_config
from assistant_kernel.core.gateway.service import GatewayService, Reply
from assistant_kernel.core.kernel import Kernel

log = logging.getLogger(__name__)
STYLES = {"success": discord.ButtonStyle.success, "danger": discord.ButtonStyle.danger,
          "primary": discord.ButtonStyle.primary, "secondary": discord.ButtonStyle.secondary}
MODAL_ACTIONS = ("answer:", "revise")
WAIT_SECONDS = 15


# Only initial interaction callbacks inherit this deadline. Retrying connect() cannot replay a POST.
_answer_deadline = ContextVar('answer_connect_deadline', default=None)


class AnswerConnector(aiohttp.TCPConnector):
    async def connect(self, req, traces, timeout):
        deadline = _answer_deadline.get()
        if deadline is None:
            return await super().connect(req, traces, timeout)
        loop = asyncio.get_running_loop()
        for attempt in range(2):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError('Answer connection deadline elapsed')
            budget = min(1.0, remaining) if attempt == 0 else remaining
            try:
                return await asyncio.wait_for(super().connect(req, traces, timeout), budget)
            except asyncio.TimeoutError:
                if attempt:
                    raise


def response_deadline():
    # Discord and the host have independent wall clocks. Budget only local processing time.
    return asyncio.get_running_loop().time() + 2.8


async def initial_response(deadline, callback, *args, bound_ack=False, **kwargs):
    budget = deadline - asyncio.get_running_loop().time()
    if budget <= 0:
        return False
    marker = _answer_deadline.set(deadline)
    try:
        request = callback(*args, **kwargs)
        if bound_ack:
            # A lost defer response must not hold the business submission in discord.py's HTTP retries.
            await asyncio.wait_for(request, budget)
        else:
            # send_modal registers the form when HTTP returns; do not cancel it after sending.
            await request
        return True
    except discord.NotFound as exc:
        if exc.code != 10062:
            raise
    except (asyncio.TimeoutError, aiohttp.ClientConnectionError):
        pass
    finally:
        _answer_deadline.reset(marker)
    return False


class CoreButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r"core:(?P<item>[0-9a-f-]{36}):(?P<action>[a-z_]+(?::\d+)?)"):
    """A card button that is routed by its custom_id, so it survives gateway restarts."""

    def __init__(self, item_id: str, action: str, label: str = "…", style: str = "secondary"):
        super().__init__(discord.ui.Button(label=label[:80], style=STYLES.get(style, STYLES["secondary"]),
                                           custom_id=f"core:{item_id}:{action}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["item"], match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.handle_button(interaction, self.item.custom_id)


class CoreModal(discord.ui.Modal):
    def __init__(self, client: "CoreDiscordClient", spec: dict[str, Any]):
        super().__init__(title=spec["title"][:45], timeout=1800)
        self.client_ref, self.inputs = client, {}
        self.card_route = spec["custom_id"]
        for field in spec["fields"][:5]:
            text_input = discord.ui.TextInput(
                label=field["label"][:45] or i18n.t("card.answer"), required=field["required"],
                default=field.get("default") or None,
                placeholder=(field.get("placeholder") or None),
                style=discord.TextStyle.paragraph if field.get("paragraph") or len(field.get("long_text", "")) > 45
                else discord.TextStyle.short, max_length=4000)
            self.inputs[field["id"]] = text_input
            self.add_item(text_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # Snapshot this form before yielding. Each opening has a distinct Discord modal ID.
        deadline = response_deadline()
        values = {key: str(item.value or "") for key, item in self.inputs.items()}
        acknowledged = await initial_response(deadline, interaction.response.defer, bound_ack=True,
                                              ephemeral=True, thinking=True)
        if not acknowledged:
            log.warning("Modal acknowledgement unavailable id=%s age_ms=%d", interaction.id,
                        (discord.utils.utcnow() - interaction.created_at).total_seconds() * 1000)
        try:
            reply = await self.client_ref.service.on_modal(
                channel_id=str(interaction.channel_id), user_id=str(interaction.user.id),
                interaction_id=str(interaction.id), custom_id=self.card_route, values=values)
        except Exception as exc:
            # A model setup error or transport URL can contain sensitive input.
            log.error("Modal processing failed id=%s type=%s", interaction.id, type(exc).__name__)
            reply = Reply(i18n.t("discord.error_reply"))
        text = reply.text or i18n.t("done.default")
        try:
            followup = interaction.followup.send(text, ephemeral=True)
            if acknowledged:
                await followup
            else:
                # Discord may have accepted the defer even when its HTTP response was lost.
                await asyncio.wait_for(followup, timeout=3)
            return
        except (discord.HTTPException, asyncio.TimeoutError, aiohttp.ClientConnectionError):
            pass
        # The interaction token could not deliver the outcome. Fall back to a private receipt.
        try:
            await interaction.user.send(text, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, asyncio.TimeoutError, aiohttp.ClientConnectionError) as exc:
            log.warning("Private modal receipt unavailable id=%s type=%s", interaction.id, type(exc).__name__)


class NewTaskModal(discord.ui.Modal):
    def __init__(self, client, project_id: str):
        super().__init__(title=i18n.t("discord.new_title"), timeout=300)
        self.client_ref, self.project_id = client, project_id
        self.goal = discord.ui.TextInput(label=i18n.t("discord.new_field"), style=discord.TextStyle.paragraph,
                                         required=True, max_length=1800)
        self.add_item(self.goal)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        project = await self.client_ref.pm_command_project(interaction)
        if project is None:
            return
        goal = str(self.goal.value).strip()
        if project != self.project_id or not goal:
            await interaction.response.send_message(i18n.t("discord.reopen_new"), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            task = await self.client_ref.kernel.create_task(project, goal=goal, origin="user",
                idempotency_key=f"discord:new:{interaction.id}", source_ref=f"discord:{interaction.channel_id}:{interaction.id}")
            reply = i18n.t("discord.new_receipt", task=task["task_id"])
        except Exception:
            log.exception("Discord new task submission failed")
            reply = i18n.t("discord.command_error")
        await interaction.followup.send(reply, ephemeral=True)


class DiscordTransport:
    def __init__(self, client: "CoreDiscordClient", guild_id: str):
        self.client, self.guild_id = client, guild_id

    async def _channel(self, channel_id: str):
        return self.client.get_channel(int(channel_id)) or await self.client.fetch_channel(int(channel_id))

    @staticmethod
    def _view(buttons) -> discord.ui.View | None:
        if not buttons:
            return None
        view = discord.ui.View(timeout=None)
        for b in buttons:
            _, item_id, action = b["custom_id"].split(":", 2)
            view.add_item(CoreButton(item_id, action, b["label"], b["style"]))
        return view

    async def send(self, channel_id, text, buttons=(), attachment=None) -> str:
        channel = await self._channel(channel_id)
        kwargs: dict[str, Any] = {"content": text, "allowed_mentions": discord.AllowedMentions.none()}
        view = self._view(buttons)
        if view is not None:
            kwargs["view"] = view
        if attachment:
            kwargs["file"] = discord.File(io.BytesIO(attachment.encode("utf-8")), filename="card.md")
        return str((await channel.send(**kwargs)).id)

    async def edit(self, channel_id, message_id, text, buttons=()) -> None:
        channel = await self._channel(channel_id)
        try:
            message = await channel.fetch_message(int(message_id))
        except discord.NotFound:
            return  # A deleted message has nothing left to retire.
        # Preserve the original content and files; retirement only adds a factual status.
        from assistant_kernel.core.gateway.render import _fit
        content = message.content
        if not content.endswith(text):
            content += "\n\n" + text
        content, full = _fit(content)
        attachments = list(message.attachments)
        if full:
            attachments.append(discord.File(io.BytesIO(full.encode("utf-8")), filename="card-history.md"))
        await message.edit(content=content, attachments=attachments, view=self._view(buttons),
                           allowed_mentions=discord.AllowedMentions.none())

    async def refresh_card(self, channel_id, message_id, body):
        channel = await self._channel(channel_id)
        message = channel.get_partial_message(int(message_id))
        try:
            await message.edit(content=body['text'], view=self._view(body['buttons']),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            return

    def link(self, channel_id, message_id=None) -> str:
        base = f"https://discord.com/channels/{self.guild_id}/{channel_id}"
        return f"{base}/{message_id}" if message_id else base


class CoreDiscordClient(discord.Client):
    def __init__(self, kernel: Kernel, config: GatewayConfig, config_path: Path | None = None,
                 token_source: Callable[[GatewayConfig], str | None] | None = None):
        intents = discord.Intents.none()
        intents.guilds = intents.guild_messages = intents.message_content = True
        super().__init__(intents=intents)
        self.kernel, self.config, self.config_path = kernel, config, config_path
        # where the bot token comes from; a changed token or guild restarts the gateway (dashboard, ROUND6)
        self.token_source = token_source
        self.token = token_source(config) if token_source else None
        self.config_mtime = config_path.stat().st_mtime if config_path and config_path.is_file() else None
        self.service = GatewayService(kernel, config, DiscordTransport(self, config.guild_id))
        self.activity_messages = {}
        self._modal_retry_notices = {}
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    async def login(self, token: str) -> None:
        # discord.py constructs its HTTP session during login, on the running event loop.
        self.http.connector = AnswerConnector(limit=0)
        await super().login(token)

    async def pm_command_project(self, interaction: discord.Interaction) -> str | None:
        route = self.config.route(str(interaction.channel_id))
        if (str(interaction.guild_id) == self.config.guild_id and route and route[1] == "pm"
                and self.config.allowed(str(interaction.user.id))):
            return route[0]
        await interaction.response.send_message(i18n.t("discord.pm_only"), ephemeral=True)
        return None

    def _register_commands(self) -> None:
        # Keep the legacy names and option signature: shared bots do not sync the remote menu.
        @self.tree.command(name="new", description=i18n.t("discord.cmd_new"))
        async def new(interaction: discord.Interaction):
            project = await self.pm_command_project(interaction)
            if project is not None:
                await interaction.response.send_modal(NewTaskModal(self, project))

        @self.tree.command(name="goal", description=i18n.t("discord.cmd_goal"))
        async def goal_command(interaction: discord.Interaction, goal: str | None = None):
            project = await self.pm_command_project(interaction)
            if project is None:
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            channel = str(interaction.channel_id)
            try:
                if goal and goal.strip():
                    reply = i18n.t("discord.goal_read_only")
                else:
                    reply = await self.service.status_text(channel)
            except Exception:
                log.exception("Discord goal command failed")
                reply = i18n.t("discord.command_error")
            await interaction.followup.send(reply, ephemeral=True)

        def simple(name):
            async def callback(interaction: discord.Interaction):
                await self._project_command(interaction, name)
            self.tree.command(name=name, description=i18n.t('discord.cmd_' + name))(callback)

        for name in ('status', 'pending', 'staff'):
            simple(name)
        @self.tree.command(name='memory', description=i18n.t('discord.cmd_memory'))
        async def memory(interaction: discord.Interaction, page: int = 1):
            await self._project_command(interaction, 'memory', page)
        if self.config.shared_bot:
            for name in ('binding', 'whoami', 'help', 'pm', 'prompt', 'stage', 'why', 'kernel-status'):
                simple(name)

            @self.tree.command(name='audit', description=i18n.t('discord.cmd_audit'))
            async def audit(interaction: discord.Interaction, mode: Literal['quick', 'full'] = 'full'):
                await self._project_command(interaction, 'audit', mode)

            @self.tree.command(name='resume', description=i18n.t('discord.cmd_resume'))
            async def resume(interaction: discord.Interaction, run_id: str | None = None):
                await self._project_command(interaction, 'resume', run_id)

            @self.tree.command(name='supervisor', description=i18n.t('discord.cmd_supervisor'))
            async def supervisor(interaction: discord.Interaction, question: str | None = None):
                await self._project_command(interaction, 'supervisor', question)

            def binding_command(name):
                async def callback(interaction: discord.Interaction, project_id: str):
                    await self._project_command(interaction, name, project_id)
                self.tree.command(name=name, description=i18n.t('discord.cmd_binding_admin'))(callback)

            for name in ('bind_project', 'unbind_project'):
                binding_command(name)

        @self.tree.command(name="cancel", description=i18n.t("discord.cmd_cancel"))
        @app_commands.describe(confirm=i18n.t("discord.cmd_cancel_confirm"))
        async def cancel(interaction: discord.Interaction, confirm: bool):
            if not confirm:
                await interaction.response.send_message(i18n.t("discord.not_cancelled"),
                                                        ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            await interaction.followup.send(
                await self.service.cancel_active(str(interaction.channel_id), str(interaction.user.id)), ephemeral=True)

    async def _project_command(self, interaction, name, value=None):
        channel = str(interaction.channel_id)
        if str(interaction.guild_id) != self.config.guild_id or not self.config.allowed(str(interaction.user.id)):
            await interaction.response.send_message(i18n.t('cmd.no_permission'), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        route = self.config.route(channel)
        try:
            if name in ('bind_project', 'unbind_project'):
                text = i18n.t('discord.managed_binding')
            elif not route:
                text = i18n.t('cmd.no_project')
            else:
                text = await self._project_reply(interaction, name, value, route)
        except Exception:
            log.exception('Discord /%s failed', name)
            text = i18n.t('discord.command_error')
        kwargs = {}
        if route and name in ('memory','status') and self.config.shared_bot and (
                name=='status' or (text!=i18n.t('gw.no_permission') and len(text)>1600)):
            owner, project = str(interaction.user.id), route[0]
            page = 1 if name=='status' else (value or 1)+1
            view = discord.ui.View(timeout=180)
            button = discord.ui.Button(label=i18n.t('memory.open' if name=='status' else 'memory.next'))
            async def show(click):
                current = self.config.route(str(click.channel_id))
                if str(click.user.id)!=owner or not current or current[0]!=project:
                    return await click.response.send_message(i18n.t('gw.no_permission'),ephemeral=True)
                await self._project_command(click,'memory',page)
            button.callback=show
            view.add_item(button)
            kwargs['view']=view
        if len(text) > 1900 and name!='memory':
            kwargs['file'] = discord.File(io.BytesIO(text.encode('utf-8')), filename='report.txt')
            text = text[:1800] + '\n' + i18n.t('card.long')
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)

    async def _project_reply(self, interaction, name, value, route):
        project, role = route
        channel = str(interaction.channel_id)
        channels = self.config.projects[project]
        if name == 'memory':
            return await self.kernel.memory_page(project,str(interaction.user.id),value or 1)
        if name == 'staff':
            return await self.service.staff_text(project)
        if name == 'help':
            return '\n'.join(f'/{cmd.name} — {cmd.description}' for cmd in self.tree.get_commands() if cmd.name != 'cancel')
        if name in ('binding', 'whoami'):
            return i18n.t('discord.route', project=project, role=role)
        if name == 'pm':
            return f'<#{channels.pm_channel_id}>'
        if name == 'supervisor':
            if not (value or '').strip():
                return f'<#{channels.supervisor_channel_id}>'
            await self.kernel.receive(project, role='supervisor', text=value.strip(), channel='discord',
                                      chat_id=channels.supervisor_channel_id, user_id=str(interaction.user.id),
                                      external_event_id=f'supervisor:{interaction.id}')
            return i18n.t('discord.consult_sent', channel=channels.supervisor_channel_id)
        if name in ('resume', 'pending'):
            cards = await self.service.pending_text(channel)
            return (i18n.t('discord.resume_cards') + '\n' if name == 'resume' else '') + cards
        if name == 'prompt':
            card = await self.kernel.card(project)
            plans = [item['content']['instruction'] for item in (card or {}).get('items', []) if item['kind'] == 'next_step']
            return '\n\n'.join(plans) or i18n.t('discord.no_plan')
        status = await self.service.status_text(channel)
        if name == 'why':
            return status + '\n' + await self.service.pending_text(channel)
        if name == 'kernel-status':
            runs = await run_activity.rows(self.kernel, [project], latest=True)
            details = [await run_activity.describe(self.kernel, row, channels.supervisor_channel_id) for row in runs]
            return status + '\n' + ('\n\n'.join(details) or i18n.t('discord.no_runs'))
        if name == 'audit':
            digest = await self.kernel.project_digest(project)
            failed = sum(r['n'] for r in digest['failures'])
            summary = i18n.t('discord.audit_summary', days=digest['days'], tasks=len(digest['tasks']),
                             actions=len(digest['card_actions']), failed=failed)
            if value == 'full':
                summary += '\n' + await self.service.iterations_text(project, [str(digest['days'])])
            return status + '\n' + summary
        return status  # /status and /stage

    async def setup_hook(self) -> None:
        self.add_dynamic_items(CoreButton)
        if not self.config.shared_bot:  # syncing would replace a shared bot's legacy slash commands
            guild = discord.Object(id=int(self.config.guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        for project_id in self.config.projects:
            await self.kernel.ensure_project(project_id)
        self.loop.create_task(self._pump())
        self.loop.create_task(self._activity_loop())

    async def _activity_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self._sync_activity()
            except Exception:
                log.exception('Discord progress update failed')
            await asyncio.sleep(15)

    async def _sync_activity(self):
        rows = await run_activity.rows(self.kernel, self.config.projects, self.activity_messages)
        for row in rows:
            rid = row['run_id']
            channels = self.config.projects.get(row['project_id'])
            if channels is None:
                continue
            previous = self.activity_messages.get(rid)
            text = await run_activity.describe(self.kernel, row, channels.supervisor_channel_id)
            if previous and previous[1] == text:
                continue
            channel = self.get_channel(int(channels.pm_channel_id))
            if channel is None or str(channel.guild.id) != self.config.guild_id:
                continue
            try:
                if previous and previous[0].channel.id == channel.id:
                    message = previous[0]
                    await message.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
                else:
                    view = discord.ui.View(timeout=None)
                    view.add_item(CoreButton(str(rid), 'activity', '运行详情'))
                    message = await channel.send(text, view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                self.activity_messages.pop(rid, None)
                continue
            except discord.HTTPException as error:
                log.warning('Discord progress update for %s: HTTP %s', rid, error.status)
                continue
            if row['status'] in ('succeeded', 'failed', 'cancelled'):
                self.activity_messages.pop(rid, None)
            else:
                self.activity_messages[rid] = message, text

    async def _pump(self) -> None:
        """Deliver outbound messages and keep cards in sync; send reminders once a minute."""
        await self.wait_until_ready()
        ticks = 0
        while not self.is_closed():
            try:
                if ticks % 5 == 0:
                    await self._reload_config()
                    await self._check_token()
                await self.service.deliver_outbox()
                await self.service.sync_cards()
                if ticks % 30 == 0:
                    await self.service.remind()
            except Exception:
                log.exception("gateway pump error")
            ticks += 1
            await asyncio.sleep(2)

    async def _reload_config(self) -> None:
        """Pick up channel routing added by project creation (config/core-discord.yaml) without a restart."""
        if not self.config_path or not self.config_path.is_file():
            return
        mtime = self.config_path.stat().st_mtime
        if mtime == self.config_mtime:
            return
        config = load_gateway_config(self.config_path)
        if config.guild_id != self.config.guild_id or config.shared_bot != self.config.shared_bot:
            await self._restart("guild changed")
            return
        for project_id in set(config.projects) - set(self.config.projects):
            await self.kernel.ensure_project(project_id)
        self.config = self.service.config = config
        self.config_mtime = mtime
        log.info("gateway routing reloaded: %s", ", ".join(sorted(config.projects)))

    async def _check_token(self) -> None:
        if self.token_source and self.token_source(self.config) != self.token:
            await self._restart("bot token changed")

    async def _restart(self, reason: str) -> None:
        """Exit so supervisord starts the gateway again with the new settings (autorestart)."""
        log.info("gateway restarting: %s", reason)
        await self.close()

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or str(message.guild.id) != self.config.guild_id:
            return
        ref = getattr(message, "reference", None)
        reference = None
        if ref and getattr(message, "type", None) == discord.MessageType.reply:
            reference = {"message_id": str(ref.message_id), "channel_id": str(ref.channel_id),
                         "guild_id": str(ref.guild_id or message.guild.id)}
        await self.service.on_message(channel_id=str(message.channel.id), user_id=str(message.author.id),
                                      message_id=str(message.id), text=message.content,
                                      reference=reference,
                                      attachments=[{"filename": a.filename, "size": a.size, "url": a.url}
                                                   for a in message.attachments])

    async def show_detail(self, interaction, identity, action, selection=None):
        activity = action in ('activity', 'activity_refresh')
        refresh = action == 'activity_refresh'
        if refresh and not (interaction.message and interaction.message.flags.ephemeral):
            await interaction.response.send_message(i18n.t('gw.no_permission'), ephemeral=True)
            return
        if refresh:
            # Deferred component update targets the existing ephemeral detail message.
            await interaction.response.defer(thinking=False)
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        kwargs = {'allowed_mentions': discord.AllowedMentions.none()}
        route = self.config.route(str(interaction.channel_id))
        try:
            if (str(interaction.guild_id) != self.config.guild_id or not self.config.allowed(str(interaction.user.id))
                    or not route or route[1] != ('pm' if activity else 'supervisor')):
                text = i18n.t('gw.no_permission')
            elif activity:
                text = await run_activity.detail_text(self.kernel, route[0], identity)
                text += f'\n查询时间 <t:{int(time.time())}:T>'
                view = discord.ui.View(timeout=None)
                view.add_item(CoreButton(identity, 'activity_refresh', '刷新'))
                kwargs['view'] = view
            else:
                _, item = await self.service._item(route[0], identity)
                if item and item.get('target', {}).get('kind') == 'task':
                    task = await self.kernel.get_task(item['target']['id'])
                    item = card_details.with_recovered_design(
                        self.kernel.settings, route[0], item, task)
                if item and action == 'design' and card_details.design_sha(item):
                    markdown = await asyncio.to_thread(card_details.read_design, self.kernel.settings, route[0], item)
                    text = f'设计版本 `{card_details.design_sha(item)[:12]}`\n{markdown}'
                elif action == 'instruction':
                    text = render.instruction_detail(item) if item and item["kind"] == "next_step" else i18n.t("gw.stale")
                elif action == 'design' or not item or not card_details.contract_sha(item):
                    text = i18n.t('gw.stale')
                else:
                    markdown = await asyncio.to_thread(card_details.read_contract, self.kernel.settings, route[0], item)
                    entries = card_details.clauses(markdown)
                    version = card_details.contract_sha(item)[:12]
                    if selection or not entries:
                        body = markdown if not entries or selection == '全文' else entries[selection]
                        text = f'送审版本 `{version}`\n{body}'
                    else:
                        text = f'送审版本 `{version}` · 选择条款查看原文。'
                        view = discord.ui.View(timeout=300)
                        menu = discord.ui.Select(placeholder='查看条款', options=[discord.SelectOption(label=k) for k in [*list(entries)[:24], '全文']])
                        async def choose(click):
                            await self.show_detail(click, identity, 'contract', menu.values[0])
                        menu.callback = choose
                        view.add_item(menu)
                        kwargs['view'] = view
        except Exception:
            log.exception('read-only Discord detail unavailable for %s', identity)
            text = '无法核对这一版本的详情，请重新打开当前卡片。'
        if len(text) > 1900:
            kwargs['file'] = discord.File(io.BytesIO(text.encode('utf-8')), filename='solution-design.md' if action == 'design' else 'detail.md')
            text = text[:1750] + '\n完整内容见附件。'
        if refresh:
            file = kwargs.pop('file', None)
            await interaction.edit_original_response(content=text, attachments=[file] if file else [], **kwargs)
        else:
            await interaction.followup.send(text, ephemeral=True, **kwargs)

    async def _offer_modal_retry(self, interaction, custom_id):
        channel = str(interaction.channel_id)
        route = self.config.route(channel)
        if not route or not self.config.allowed(str(interaction.user.id)):
            return
        now = asyncio.get_running_loop().time()
        previous_id, previous_time = self._modal_retry_notices.get(channel, (None, 0))
        if previous_id == custom_id and now - previous_time < 60:
            return
        self._modal_retry_notices[channel] = (custom_id, now)
        _, item_id, action = custom_id.split(":", 2)
        _, item = await self.service._item(route[0], item_id)
        if item is None:
            return
        from assistant_kernel.core.gateway.render import button
        await self.service.transport.send(channel, i18n.t("discord.modal_retry"),
            [button(item_id, action, i18n.t("discord.reopen_form"))])

    async def handle_button(self, interaction: discord.Interaction, custom_id: str) -> None:
        action = custom_id.split(":", 2)[2]
        if action in ('activity', 'activity_refresh', 'contract', 'instruction', 'design'):
            await self.show_detail(interaction, custom_id.split(':')[1], action)
            return
        if action.startswith(MODAL_ACTIONS):
            deadline = response_deadline()
            reply: Reply = await self.service.on_button(
                channel_id=str(interaction.channel_id), user_id=str(interaction.user.id),
                interaction_id=str(interaction.id), custom_id=custom_id)
            if reply.modal:
                modal = CoreModal(self, reply.modal)
                if not await initial_response(deadline, interaction.response.send_modal, modal):
                    log.warning("Modal open unavailable id=%s age_ms=%d", interaction.id,
                                (discord.utils.utcnow() - interaction.created_at).total_seconds() * 1000)
                    await self._offer_modal_retry(interaction, custom_id)
            else:
                await interaction.response.send_message(
                    reply.text or i18n.t("done.default"), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            reply = await self.service.on_button(channel_id=str(interaction.channel_id),
                                                 user_id=str(interaction.user.id),
                                                 interaction_id=str(interaction.id), custom_id=custom_id)
        except Exception:
            log.exception("button %s failed", custom_id)
            reply = Reply(i18n.t("discord.error_reply"))
        await interaction.followup.send(reply.text or i18n.t("done.default"),
                                        ephemeral=True)


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = KernelSettings.from_environment()
    path = Path(os.environ.get("CORE_DISCORD_CONFIG") or settings.data_root / "config" / "core-discord.yaml")

    def token_of(config: GatewayConfig) -> str | None:
        return bot_token(settings, config, shared_fallback=config.shared_bot)

    while True:   # a fresh installation waits until the dashboard has saved a guild and a bot token (ROUND6)
        config = load_gateway_config(path)
        token = token_of(config)
        if config.guild_id and token:
            break
        log.info("waiting for Discord settings (guild and bot token; see the dashboard)")
        time.sleep(WAIT_SECONDS)
    CoreDiscordClient(Kernel(settings), config, path, token_of).run(token, log_handler=None)


if __name__ == "__main__":
    run()
