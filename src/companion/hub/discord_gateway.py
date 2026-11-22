"""Discord Gateway transport: one bot client per AI, all feeding the same Hub."""
from __future__ import annotations

import io
import logging
from pathlib import Path

import discord
from discord import app_commands

from companion.hub.core import Attachment, Hub, Incoming
from companion.hub.text import split_message


log = logging.getLogger(__name__)
NO_PINGS = discord.AllowedMentions.none()
# (name, description, argument name, argument description) for the Discord slash-command picker.
SLASH_COMMANDS = [
    ("help", "查看用法", None, None),
    ("list", "列出最近的任务", None, None),
    ("new", "在当前线程开始新会话（清空上下文，线程保留）", None, None),
    ("stop", "中止当前线程里正在运行的回合", None, None),
    ("delete", "删除任务及其线程", "target", "序号（见 /list）或 #任务ID"),
    ("memory", "查看所有 AI 共享的记忆", None, None),
    ("remember", "添加一条共享记忆", "content", "例如：画像：我习惯先看结论"),
    ("forget", "删除一条共享记忆", "number", "序号（见 /memory）"),
]


class AgentClient(discord.Client):
    def __init__(self, agent: str, gateway: "DiscordGateway", *, commands: bool = False):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=NO_PINGS)
        self.agent = agent
        self.gateway = gateway
        self.tree = app_commands.CommandTree(self)
        self.has_commands = commands
        self.synced = False
        if commands:
            for name, description, arg, arg_description in SLASH_COMMANDS:
                self.tree.add_command(self._slash(name, description, arg, arg_description))

    def _slash(self, name, description, arg, arg_description) -> app_commands.Command:
        gateway = self.gateway

        async def run(interaction: discord.Interaction, value: str = ""):
            await gateway.answer_slash(interaction, name, value)

        if arg is None:
            async def callback(interaction: discord.Interaction):
                await run(interaction)
        else:
            @app_commands.describe(value=arg_description)
            @app_commands.rename(value=arg)
            async def callback(interaction: discord.Interaction, value: str):
                await run(interaction, value)
        return app_commands.Command(name=name, description=description, callback=callback)

    async def on_ready(self):
        log.info("%s 已连接为 %s (%s)", self.agent, self.user, self.user.id)
        if self.gateway.hub is not None:
            self.gateway.hub.register_bot(self.agent, self.user.id, self.user.name,
                                          getattr(self.user, "global_name", None), getattr(self.user, "display_name", None))
        if not self.synced:
            # Syncing replaces whatever this application registered before (e.g. cc-connect's /list);
            # bots without hub commands are synced empty so stale commands disappear from the picker.
            self.synced = True
            try:
                synced = await self.tree.sync()
                if self.has_commands:
                    log.info("%s 已注册斜杠命令：%s", self.agent, " ".join("/" + c.name for c in synced))
            except discord.HTTPException as exc:
                log.warning("%s 同步斜杠命令失败：%s", self.agent, exc)
            # cc-connect registered its commands per server (guild_id). Those shadow the global ones
            # and carry other parameters, so clear every server-scoped command this bot owns.
            for guild in self.guilds:
                try:
                    stale = await self.tree.fetch_commands(guild=guild)
                    if stale:
                        await self.tree.sync(guild=guild)  # nothing is registered per guild: clears them
                        log.info("%s 已清除服务器 %s 里的旧斜杠命令：%s", self.agent, guild.id,
                                 " ".join("/" + c.name for c in stale))
                except discord.HTTPException as exc:
                    log.warning("%s 清除服务器 %s 的旧斜杠命令失败：%s", self.agent, guild.id, exc)

    async def setup_hook(self):
        self.tree.on_error = self.on_slash_error

    async def on_slash_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        log.warning("%s 斜杠命令出错：%s", self.agent, error)
        if isinstance(error, (app_commands.CommandSignatureMismatch, app_commands.CommandNotFound)):
            text = "这个命令是旧版本留下的，已在 Hub 启动时清理。请完全退出并重开 Discord，再从 `/` 列表里重新选择命令。"
        else:
            text = "❌ 命令执行出错，详情见 Hub 日志。"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass

    async def on_message(self, message: discord.Message):
        if message.author.bot or self.gateway.hub is None:
            return
        try:
            await self.gateway.hub.handle(self.gateway.to_incoming(message))
        except Exception:
            log.exception("message handling failed")


class DiscordGateway:
    def __init__(self, agents: list[str], *, command_bot: str | None = None):
        command_bot = command_bot or agents[0]
        self.clients = {agent: AgentClient(agent, self, commands=agent == command_bot) for agent in agents}
        self.hub: Hub | None = None

    async def answer_slash(self, interaction: discord.Interaction, name: str, value: str):
        channel = interaction.channel
        in_thread = isinstance(channel, discord.Thread)
        await interaction.response.defer(thinking=True)
        try:
            reply = await self.hub.slash_command(
                user_id=interaction.user.id, guild_id=interaction.guild_id, channel_id=interaction.channel_id,
                in_thread=in_thread, author_name=interaction.user.display_name, name=name, arg=value or "")
        except Exception:
            log.exception("slash command failed")
            reply = "❌ 命令执行出错，详情见 Hub 日志。"
        chunks = split_message(reply) or ["（无内容）"]
        for chunk in chunks:
            await interaction.followup.send(chunk, allowed_mentions=NO_PINGS)

    # ---- inbound -----------------------------------------------------------
    def agent_for_user(self, user_id: int) -> str | None:
        for agent, client in self.clients.items():
            if client.user and client.user.id == user_id:
                return agent
        return None

    def mentioned_agents(self, message: discord.Message) -> list[str]:
        found: list[str] = []
        for user in message.mentions:
            agent = self.agent_for_user(user.id)
            if agent and agent not in found:
                found.append(agent)
        # Discord autocomplete sometimes inserts the bot's managed role instead of the bot.
        for role in message.role_mentions:
            bot_id = getattr(role.tags, "bot_id", None) if role.tags else None
            agent = self.agent_for_user(bot_id) if bot_id else None
            if agent and agent not in found:
                found.append(agent)
        return found

    def to_incoming(self, message: discord.Message) -> Incoming:
        channel = message.channel
        in_thread = isinstance(channel, discord.Thread)
        return Incoming(
            message_id=message.id,
            author_id=message.author.id,
            author_name=message.author.display_name,
            content=message.content,
            channel_id=channel.id,
            guild_id=message.guild.id if message.guild else None,
            in_thread=in_thread,
            parent_channel_id=channel.parent_id if in_thread else None,
            mentioned_agents=self.mentioned_agents(message),
            attachments=[Attachment(a.filename, a.size, a.content_type or "", self._saver(a)) for a in message.attachments],
        )

    @staticmethod
    def _saver(attachment: discord.Attachment):
        async def save(path: Path):
            await attachment.save(path)
        return save

    # ---- Transport ---------------------------------------------------------
    async def _channel(self, agent: str, channel_id: int):
        client = self.clients[agent]
        return client.get_channel(channel_id) or await client.fetch_channel(channel_id)

    async def create_thread(self, agent: str, channel_id: int, message_id: int, name: str) -> int:
        channel = await self._channel(agent, channel_id)
        minutes = self.hub.config.thread_auto_archive_minutes if self.hub else 1440
        try:
            thread = await channel.get_partial_message(message_id).create_thread(name=name, auto_archive_duration=minutes)
        except discord.HTTPException as exc:
            if exc.code != 160004:
                raise
            # "A thread has already been created for this message" (by the user, another
            # bot or a second hub instance). A message thread shares the message's id: reuse it.
            log.warning("message %s already has a thread; reusing it", message_id)
            thread = await self._channel(agent, message_id)
        # Make every AI bot a thread member so all of them receive messages there.
        for other, client in self.clients.items():
            if other == agent and getattr(thread, "owner_id", None) == getattr(client.user, "id", None):
                continue
            try:
                await (await self._channel(other, thread.id)).join()
            except discord.HTTPException as exc:
                log.warning("%s could not join thread %s: %s", other, thread.id, exc)
        return thread.id

    async def send(self, agent: str, channel_id: int, text: str) -> int:
        channel = await self._channel(agent, channel_id)
        return (await channel.send(text, allowed_mentions=NO_PINGS)).id

    async def send_image(self, agent: str, channel_id: int, data: bytes, filename: str) -> None:
        channel = await self._channel(agent, channel_id)
        await channel.send(file=discord.File(io.BytesIO(data), filename=filename), allowed_mentions=NO_PINGS)

    async def edit(self, agent: str, channel_id: int, message_id: int, text: str) -> None:
        channel = await self._channel(agent, channel_id)
        await channel.get_partial_message(message_id).edit(content=text, allowed_mentions=NO_PINGS)

    async def react(self, agent: str, channel_id: int, message_id: int, emoji: str) -> None:
        channel = await self._channel(agent, channel_id)
        await channel.get_partial_message(message_id).add_reaction(emoji)

    async def delete_thread(self, agent: str, thread_id: int) -> bool:
        client = self.clients.get(agent)
        if client is None or client.user is None:
            return False
        try:
            channel = await self._channel(agent, thread_id)
        except discord.NotFound:
            return True
        # Same protections as cc-connect thread_delete.go: only threads this bot owns, in our guild.
        if not isinstance(channel, discord.Thread) or channel.owner_id != client.user.id:
            return False
        if self.hub and self.hub.guild_id and channel.guild.id != self.hub.guild_id:
            return False
        try:
            await channel.delete()
        except discord.NotFound:
            pass
        return True
