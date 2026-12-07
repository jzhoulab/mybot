#!/usr/bin/env python3
"""Discord bridge for the standalone chatbot backbone."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

try:
    import discord
    from discord import app_commands
except ImportError as exc:  # pragma: no cover - import guard for runtime only
    raise SystemExit(
        "discord.py is required. Install it with: python3 -m pip install -U discord.py"
    ) from exc

from app import feedback as fb
from app import pulse_figures, relay_protocol
from app.followups import STATE_DIR, FollowUps, follow_up_note
from app.api_auth import authorize
from app.logging_setup import get_logger

log = get_logger("mybot.discord", "discord.log")

TRUTHY = {"1", "true", "yes", "on"}


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in TRUTHY


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def parse_id_set(raw: str, *, label: str) -> set[int]:
    values: set[int] = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            values.add(int(chunk))
        except ValueError as exc:
            raise SystemExit(f"{label} must be a comma-separated list of integers") from exc
    return values


def split_for_discord(text: str, limit: int = 1900) -> list[str]:
    clean = text.strip() or "(empty response)"
    if len(clean) <= limit:
        return [clean]

    chunks: list[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n\n", 0, limit)
        if split_at < 0:
            split_at = remaining.rfind("\n", 0, limit)
        if split_at < 0:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at < 0:
            split_at = limit
        chunk = remaining[:split_at].rstrip()
        if not chunk:
            chunk = remaining[:limit]
            split_at = limit
        chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()
    return chunks


def command_argument(text: str, prefix: str) -> str | None:
    lowered = text.lower()
    prefix_lower = prefix.lower()
    if lowered == prefix_lower:
        return ""
    if lowered.startswith(prefix_lower + " "):
        return text[len(prefix) :].strip()
    return None


# -- Bot-to-bot relay ----------------------------------------------------
# The envelope format and the rules live in app/relay_protocol.py (shared
# with the Slack bridge and the server).


def build_relay_ask(*, request_id: str, actor_id: str, display_name: str, question: str) -> str:
    return question + relay_protocol.trailer("discord", "ask", request_id, actor_id=actor_id, name=display_name)


def build_relay_answer(*, request_id: str, answer: str) -> str:
    return relay_protocol.neutralize(answer) + relay_protocol.trailer("discord", "ans", request_id)


def parse_relay(text: str) -> dict[str, Any] | None:
    return relay_protocol.parse(text)


@dataclass
class BridgeConfig:
    discord_bot_token: str
    chatbot_base_url: str
    allowed_channel_ids: set[int]
    auto_reply_channel_ids: set[int]
    require_mention_in_guilds: bool
    enable_message_content: bool
    use_trajectory_memory: bool
    request_timeout_seconds: int
    max_output_tokens: int | None
    command_guild_id: int | None
    message_coalesce_seconds: float
    # One shared session per guild channel (multi-person context) instead of
    # one per (channel, user). DMs are always per-user.
    group_sessions: bool
    # Record non-addressed messages from explicitly listed channels into the
    # channel session so the bot has context when it IS addressed.
    observe_channels: bool
    # Set the per-guild nickname to '<handle>-mybot' so a team's instances are
    # distinguishable in a shared server.
    set_guild_nickname: bool
    # Discord user ids of other mybot instances we trust to relay human asks
    # (each teammate's bot). Their relay-tagged messages are answered instead of
    # ignored by the usual bot-author filter.
    sibling_bot_ids: set[int]


@dataclass
class PendingChatRequest:
    actor_id: str
    user_key: str
    session_key: str
    message_text: str
    memory_scope: str
    target_user_id: str | None = None
    discord_message: discord.Message | None = None
    interaction: discord.Interaction | None = None
    display_name: str = ""
    channel_kind: str = "dm"
    channel_label: str = ""
    # "down": this message is a note on an answer that missed (after a 👎).
    feedback: str = ""


@dataclass
class ChatRequestBuffer:
    requests: list[PendingChatRequest]
    version: int = 0
    task: asyncio.Task[None] | None = None


class ChatbotApi:
    def __init__(self, config: BridgeConfig) -> None:
        self.config = config

    async def fetch_bot_name(self) -> str:
        """The instance's display name (e.g. 'alice-mybot') from /health, so the
        bridge can name itself consistently in shared servers."""
        def _get() -> str:
            request = urllib.request.Request(
                url=f"{self.config.chatbot_base_url.rstrip('/')}/health", method="GET"
            )
            authorize(request)
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    parsed = json.loads(response.read().decode("utf-8"))
            except (urllib.error.URLError, json.JSONDecodeError, OSError):
                return ""
            return str(parsed.get("bot_name") or "") if isinstance(parsed, dict) else ""

        return await asyncio.to_thread(_get)

    async def outbox(self, platform: str = "discord") -> list[dict[str, Any]]:
        """Messages the server wants pushed (e.g. the daily briefing)."""
        def _get() -> list[dict[str, Any]]:
            request = urllib.request.Request(
                url=f"{self.config.chatbot_base_url.rstrip('/')}/outbox?platform={platform}", method="GET"
            )
            authorize(request)
            try:
                with urllib.request.urlopen(request, timeout=15) as response:
                    parsed = json.loads(response.read().decode("utf-8"))
            except (urllib.error.URLError, json.JSONDecodeError, OSError):
                return []
            items = parsed.get("items") if isinstance(parsed, dict) else None
            return [item for item in items or [] if isinstance(item, dict)]

        return await asyncio.to_thread(_get)

    async def channel_call(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """The team channel endpoints (GET when payload is None). Never raises:
        the channel mirror is best-effort and must not take the bridge down."""
        def _call() -> dict[str, Any]:
            url = f"{self.config.chatbot_base_url.rstrip('/')}{path}"
            if payload is None:
                request = urllib.request.Request(url=url, method="GET")
                authorize(request)
                try:
                    with urllib.request.urlopen(request, timeout=15) as response:
                        parsed = json.loads(response.read().decode("utf-8"))
                except (urllib.error.URLError, json.JSONDecodeError, OSError):
                    return {}
                return parsed if isinstance(parsed, dict) else {}
            try:
                return self._post_json(path, payload)
            except RuntimeError:
                return {}

        return await asyncio.to_thread(_call)

    async def outbox_ack(self, item_id: str, channel_id: str = "") -> None:
        await asyncio.to_thread(self._post_json, "/outbox/ack", {"id": item_id, "channel_id": channel_id})

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            url=f"{self.config.chatbot_base_url.rstrip('/')}{path}",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
        )
        authorize(request)
        request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(
                request, timeout=self.config.request_timeout_seconds
            ) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            # The server's error is one sentence meant for the asker; the
            # rest of the body (and any CLI dump) belongs in the log only.
            try:
                error = str(json.loads(body).get("error") or "")
            except (ValueError, AttributeError):
                error = ""
            raise RuntimeError(error or f"Chat API HTTP {exc.code}: {body[:300]}") from exc
        except urllib.error.URLError as exc:
            log.warning("chat server unreachable: %s", exc)
            raise RuntimeError("mybot's server isn't reachable right now. Please try again in a minute.") from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Chat API returned invalid JSON: {raw[:500]}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("Chat API returned a non-object JSON payload")
        if not parsed.get("ok", False):
            raise RuntimeError(str(parsed.get("error") or "Chat API returned ok=false"))
        return parsed

    async def chat(
        self,
        *,
        actor_id: str,
        user_key: str,
        session_key: str,
        message: str,
        memory_scope: str = "private",
        target_user_id: str | None = None,
        return_sources: bool = True,
        display_name: str = "",
        channel_kind: str = "",
        channel_label: str = "",
        feedback: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "actor_id": actor_id,
            "user": user_key,
            "session_key": session_key,
            "message": message,
            "memory_scope": memory_scope,
            "use_trajectory_memory": self.config.use_trajectory_memory,
            "return_sources": return_sources,
        }
        if feedback:
            payload["feedback"] = feedback
            payload["platform"] = "discord"
        if display_name:
            payload["actor_display_name"] = display_name
        if channel_kind:
            payload["channel_kind"] = channel_kind
        if channel_label:
            payload["channel_label"] = channel_label
        if target_user_id:
            payload["target_user_id"] = target_user_id
        if self.config.max_output_tokens is not None:
            payload["max_output_tokens"] = self.config.max_output_tokens
        return await asyncio.to_thread(self._post_json, "/chat", payload)

    async def observe(
        self,
        *,
        actor_id: str,
        user_key: str,
        session_key: str,
        message: str,
        display_name: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "actor_id": actor_id,
            "user": user_key,
            "session_key": session_key,
            "message": message,
        }
        if display_name:
            payload["actor_display_name"] = display_name
            payload["author_label"] = display_name
        return await asyncio.to_thread(self._post_json, "/sessions/observe", payload)

    async def record_feedback(
        self, *, actor_id: str, user_key: str, session_key: str,
        display_name: str = "", channel_label: str = "",
    ) -> dict[str, Any]:
        payload = {
            "action": "record", "rating": "down", "platform": "discord",
            "actor_id": actor_id, "user": user_key, "session_key": session_key,
            "actor_display_name": display_name, "channel_label": channel_label,
        }
        return await asyncio.to_thread(self._post_json, "/feedback", payload)

    async def reset_session(self, *, user_key: str, session_key: str) -> dict[str, Any]:
        payload = {"user": user_key, "session_key": session_key}
        return await asyncio.to_thread(self._reset_session, payload)

    async def promote_memory(
        self,
        *,
        actor_id: str,
        scope: str,
        text: str,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "actor_id": actor_id,
            "scope": scope,
            "text": text,
        }
        if tags:
            payload["tags"] = tags
        return await asyncio.to_thread(self._post_json, "/memory/promote", payload)

    async def set_owner_identity(self, *, actor_id: str, display_name: str) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._post_json,
            "/owner/identity",
            {"action": "set", "actor_id": actor_id, "display_name": display_name},
        )

    async def session_history(
        self,
        *,
        user_key: str,
        session_key: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        payload = {
            "user": user_key,
            "session_key": session_key,
            "limit": limit,
        }
        return await asyncio.to_thread(self._post_json, "/sessions/history", payload)

    def _reset_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._post_json("/sessions/reset", payload)
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return {"ok": True, "already_empty": True}
            raise


class DiscordBridgeClient(discord.Client):
    def __init__(self, config: BridgeConfig, api: ChatbotApi) -> None:
        # reactions: a 👎 on an answer asks what missed (not a privileged intent).
        intents = discord.Intents(guilds=True, messages=True, reactions=True)
        intents.message_content = config.enable_message_content
        super().__init__(intents=intents)
        self.config = config
        self.api = api
        self.tree = app_commands.CommandTree(self)
        self.safe_mentions = discord.AllowedMentions.none()
        self.chat_buffers: dict[str, ChatRequestBuffer] = {}
        # The team channels the owner connected in the menu app (from the
        # server), and bots the owner blocked from relaying.
        self.team_channel_ids: set[int] = set()
        self.blocked_bot_ids: set[int] = set()
        self.relay_limiter = relay_protocol.RateLimiter()
        # Questions whose answer failed, asked again until one lands (app/followups.py).
        self.follow_ups = FollowUps(STATE_DIR / "followups-discord.json")
        # Which bot messages answered which chat, and who owes a note after a 👎.
        self.answers = fb.AnswerLedger()
        self.pending_feedback = fb.PendingFeedback()
        self._register_commands()

    def _register_commands(self) -> None:
        @self.tree.command(
            name="chat",
            description="Send a private-scope message to the standalone chatbot.",
        )
        @app_commands.describe(message="Message to send to the chatbot")
        async def chat_command(interaction: discord.Interaction, message: str) -> None:
            print(
                f"/chat invoked by user={interaction.user.id} "
                f"channel={getattr(interaction.channel, 'id', 'unknown')} "
                f"age_s={self._interaction_age_seconds(interaction):.3f}"
            )
            if not self._interaction_allowed(interaction):
                await interaction.response.send_message(
                    "This channel is not allowed for the bot bridge.",
                    ephemeral=True,
                    allowed_mentions=self.safe_mentions,
                )
                return

            text = normalize_text(message)
            if not text:
                await interaction.response.send_message(
                    "Message cannot be empty.",
                    ephemeral=True,
                    allowed_mentions=self.safe_mentions,
                )
                return

            await interaction.response.defer(thinking=True)
            channel_kind, channel_label = self._channel_kind_label(interaction.channel)
            await self._enqueue_chat_request(
                PendingChatRequest(
                    actor_id=self._actor_id(interaction.user.id),
                    user_key=self._user_key(interaction.user.id),
                    session_key=self._session_key_for_channel(
                        user_id=interaction.user.id,
                        channel=interaction.channel,
                    ),
                    message_text=text,
                    memory_scope="private",
                    interaction=interaction,
                    display_name=interaction.user.display_name,
                    channel_kind=channel_kind,
                    channel_label=channel_label,
                )
            )

        @self.tree.command(
            name="new",
            description="Reset this Discord conversation's chatbot session.",
        )
        async def new_command(interaction: discord.Interaction) -> None:
            print(
                f"/new invoked by user={interaction.user.id} "
                f"channel={getattr(interaction.channel, 'id', 'unknown')} "
                f"age_s={self._interaction_age_seconds(interaction):.3f}"
            )
            if not self._interaction_allowed(interaction):
                await interaction.response.send_message(
                    "This channel is not allowed for the bot bridge.",
                    ephemeral=True,
                    allowed_mentions=self.safe_mentions,
                )
                return

            await interaction.response.defer(thinking=True, ephemeral=True)
            try:
                await self.api.reset_session(
                    user_key=self._user_key(interaction.user.id),
                    session_key=self._session_key_for_channel(
                        user_id=interaction.user.id,
                        channel=interaction.channel,
                    ),
                )
            except RuntimeError as exc:
                await interaction.followup.send(
                    f"Session reset failed: {exc}",
                    ephemeral=True,
                    allowed_mentions=self.safe_mentions,
                )
                return

            await interaction.followup.send(
                "Started a fresh session for this Discord context.",
                ephemeral=True,
                allowed_mentions=self.safe_mentions,
            )

    async def _outbox_loop(self) -> None:
        """Deliver server-initiated messages (the morning briefing) as DMs.
        Each item is acknowledged only after it is sent, so a bridge restart
        or a Discord outage delays delivery instead of losing it."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                for item in await self.api.outbox("discord"):
                    target = str(item.get("target_user_id") or "")
                    if not target.isdigit():
                        await self.api.outbox_ack(str(item.get("id")))
                        continue
                    user = self.get_user(int(target)) or await self.fetch_user(int(target))
                    channel = user.dm_channel or await user.create_dm()
                    await self._send_with_figures(channel, str(item.get("text") or ""), item.get("figures") or {})
                    # The DM channel lets the phone's pulse open this conversation.
                    await self.api.outbox_ack(str(item.get("id")), str(channel.id))
                    log.info("delivered outbox item %s to %s", item.get("id"), target)
            except Exception as exc:  # keep the loop alive; retry next tick
                log.warning("outbox delivery failed: %s", exc)
            await asyncio.sleep(60)

    # -- team channel ------------------------------------------------------

    def _channel_view(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict) or "channels" not in data:
            return
        previous = self.team_channel_ids
        self.team_channel_ids = {
            int(c["channel_id"]) for c in data.get("channels") or []
            if isinstance(c, dict) and str(c.get("channel_id") or "").isdigit()
        }
        self.blocked_bot_ids = {int(b) for b in data.get("blocked_bots") or [] if str(b).isdigit()}
        for channel_id in self.team_channel_ids - previous:
            self.loop.create_task(self._backfill_team_channel(channel_id))

    def _in_team_channel(self, channel: Any) -> bool:
        return getattr(channel, "id", None) in self.team_channel_ids

    def _relay_trusted(self, message: discord.Message) -> bool:
        """Bots allowed to relay asks to us: the configured siblings anywhere,
        and any bot in the owner's connected team channel unless blocked. Those
        bots' asks get the same teammate view any human there gets."""
        author = message.author.id
        if author in self.blocked_bot_ids:
            return False
        return author in self.config.sibling_bot_ids or self._in_team_channel(message.channel)

    async def _sync_loop(self) -> None:
        """Tell the server who this bot is and where it can post, so the menu
        app can offer those channels to connect."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                channels = []
                for guild in self.guilds:
                    for ch in guild.text_channels:
                        perms = ch.permissions_for(guild.me)
                        if not (perms.view_channel and perms.send_messages):
                            continue
                        channels.append({
                            "id": str(ch.id), "name": ch.name, "guild": guild.name,
                            "session_key": self._session_key_for_channel(user_id=0, channel=ch),
                            "label": self._channel_kind_label(ch)[1],
                        })
                name = await self.api.fetch_bot_name()
                assert self.user is not None
                data = await self.api.channel_call("/channel/sync", {
                    "platform": "discord", "self_id": str(self.user.id),
                    "self_name": name or self.user.display_name, "channels": channels,
                })
                if data:
                    self._channel_view(data)
            except Exception as exc:
                log.warning("team channel sync failed: %s", exc)
            await asyncio.sleep(300)

    def _feed_row(self, message: discord.Message) -> dict[str, Any]:
        reference = getattr(message, "reference", None)
        return {
            "id": str(message.id),
            "ts": message.created_at.timestamp(),
            "author_id": str(message.author.id),
            "author_name": message.author.display_name,
            "is_bot": bool(message.author.bot),
            "text": self._resolve_mentions(message, message.content or ""),
            "reply_to": str(getattr(reference, "message_id", "") or ""),
            "mention_ids": [str(m.id) for m in message.mentions],
        }

    async def _feed(self, messages: list[discord.Message]) -> None:
        by_channel: dict[int, list[discord.Message]] = {}
        for m in messages:
            if self._in_team_channel(m.channel):
                by_channel.setdefault(m.channel.id, []).append(m)
        for channel_id, batch in by_channel.items():
            await self.api.channel_call("/channel/feed", {
                "platform": "discord", "channel_id": str(channel_id),
                "messages": [self._feed_row(m) for m in batch],
            })

    async def _backfill_team_channel(self, channel_id: int) -> None:
        channel = self.get_channel(channel_id)
        if channel is None:
            return
        try:
            history = [m async for m in channel.history(limit=60)]
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.info("team channel backfill unavailable: %s", exc)
            return
        await self._feed(list(reversed(history)))

    async def _team_channel_loop(self) -> None:
        """Post what the owner wrote in the menu app's channel view."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                data = await self.api.channel_call("/channel/outbox?platform=discord")
                if data:
                    self._channel_view(data)
                for item in data.get("items") or []:
                    await self._post_team_item(item)
            except Exception as exc:
                log.warning("team channel delivery failed: %s", exc)
            await asyncio.sleep(2)

    async def _post_team_item(self, item: dict[str, Any]) -> None:
        item_id = str(item.get("id") or "")
        channel = self.get_channel(int(item.get("channel_id") or 0))
        if channel is None:
            await self.api.channel_call("/channel/outbox/ack", {"id": item_id, "error": "channel not visible to the bot"})
            return
        reference = None
        reply_to = str(item.get("reply_to") or "")
        if reply_to.isdigit():
            reference = discord.MessageReference(message_id=int(reply_to), channel_id=channel.id, fail_if_not_exists=False)
        # Ping exactly who the owner picked; an ask must really mention the
        # receiving bot or its bridge won't treat it as addressed.
        mentions = discord.AllowedMentions(
            everyone=False, roles=False, replied_user=False,
            users=[discord.Object(id=int(m)) for m in item.get("mention_ids") or [] if str(m).isdigit()],
        )
        try:
            sent = await channel.send(str(item.get("text") or "")[:2000], allowed_mentions=mentions, reference=reference)
        except discord.HTTPException as exc:
            await self.api.channel_call("/channel/outbox/ack", {"id": item_id, "error": str(exc)[:300]})
            return
        await self.api.channel_call("/channel/outbox/ack", {"id": item_id, "message_id": str(sent.id)})
        await self._feed([sent])
        ask = item.get("answer_self")
        if isinstance(ask, dict) and ask.get("question"):
            self.loop.create_task(self._answer_owner_in_channel(item_id, sent, ask))

    async def _answer_owner_in_channel(self, item_id: str, sent: discord.Message, ask: dict[str, Any]) -> None:
        """The owner @mentioned this bot from the menu app: answer in the
        channel, as a reply. It's public, so it gets teammate-level data."""
        owner = str(ask.get("actor_id") or "")
        owner_int = int(owner) if owner.isdigit() else 0
        try:
            async with sent.channel.typing():
                result = await self.api.chat(
                    actor_id=owner, user_key=self._user_key(owner_int) if owner_int else f"discord-user-{owner}",
                    session_key=self._session_key_for_channel(user_id=owner_int, channel=sent.channel),
                    message=str(ask["question"])[:4000], memory_scope="private",
                    display_name=str(ask.get("name") or ""), channel_kind="group",
                    channel_label=self._channel_kind_label(sent.channel)[1],
                )
            answer = result.get("text") or "(empty response)"
        except Exception as exc:
            log.exception("owner channel answer failed")
            answer = f"(couldn't answer: {exc})"
        await self._send_channel_text(sent.channel, relay_protocol.neutralize(answer), reference=sent)
        await self.api.channel_call("/channel/outbox/ack", {"id": item_id, "answered": True})

    async def setup_hook(self) -> None:
        self.loop.create_task(self._outbox_loop())
        self.loop.create_task(self._follow_up_loop())
        # Off for a test sibling sharing this server (scripts/run_test_sibling_bridge.sh).
        if env_bool("MYBOT_TEAM_CHANNEL", True):
            self.loop.create_task(self._sync_loop())
            self.loop.create_task(self._team_channel_loop())
        if self.config.command_guild_id:
            guild = discord.Object(id=self.config.command_guild_id)
            self.tree.copy_global_to(guild=guild)
            try:
                synced = await self.tree.sync(guild=guild)
            except discord.Forbidden:
                print(
                    "Guild command sync failed with Missing Access. "
                    "Check that the bot is installed in the target server with "
                    "'bot' and 'applications.commands' scopes."
                )
            else:
                print(
                    f"Synced {len(synced)} Discord app commands to guild {self.config.command_guild_id}"
                )
                return

        synced = await self.tree.sync()
        print(f"Synced {len(synced)} global Discord app commands")

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("logged in as %s (%s)", self.user, self.user.id)
        await self._apply_bot_nickname()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._apply_bot_nickname(guilds=[guild])

    async def _apply_bot_nickname(self, guilds: list[discord.Guild] | None = None) -> None:
        """Name this instance '<handle>-mybot' in every server so a team running
        many instances can tell whose bot is whose. Best-effort — needs the
        Change Nickname permission; skipped silently if denied."""
        if not self.config.set_guild_nickname:
            return
        name = await self.api.fetch_bot_name()
        if not name:
            return
        for guild in (guilds if guilds is not None else list(self.guilds)):
            member = guild.me
            if member is None or member.nick == name:
                continue
            try:
                await member.edit(nick=name)
                log.info("set nickname %r in guild %s", name, guild.id)
            except discord.Forbidden:
                log.info("no permission to set nickname in guild %s (need Change Nickname)", guild.id)
            except discord.HTTPException:
                log.warning("failed to set nickname in guild %s", guild.id, exc_info=True)

    async def on_disconnect(self) -> None:
        log.warning("disconnected from Discord; waiting for reconnect (messages sent now are missed)")

    async def on_resumed(self) -> None:
        log.info("session resumed after reconnect")

    async def on_message(self, message: discord.Message) -> None:
        # Mirror the team channel (every author, this bot included) for the
        # menu app's channel view.
        if self._in_team_channel(message.channel):
            await self._feed([message])
        if message.author.bot:
            if self.user is None or message.author.id == self.user.id:
                return
            # A trusted mybot relaying a human's question gets answered; other
            # bot chatter there is kept as context, never answered.
            relay = relay_protocol.parse(message.content or "")
            if relay and relay["kind"] == "ask" and self._relay_trusted(message):
                await self._handle_relay(message, relay)
            elif message.guild is not None and self._in_team_channel(message.channel):
                await self._maybe_observe_message(message, relay_protocol.strip(message.content or ""))
            return
        if not self.config.enable_message_content:
            return
        if not self._channel_allowed(message.channel):
            return
        if self.user is None:
            return

        raw_text = message.content or ""
        pending = self._pending_feedback_for(message)
        if message.guild is not None:
            if pending is None and not self._should_reply_in_guild_message(message):
                await self._maybe_observe_message(message, raw_text)
                return
            raw_text = self._strip_bot_mentions(raw_text)
        raw_text = self._resolve_mentions(message, raw_text)

        text = normalize_text(raw_text)
        if not text:
            return
        if pending is not None:
            self.pending_feedback.take(message.channel.id, message.author.id, time.monotonic())
            if not text.startswith("!"):
                await self._handle_feedback_note(message, text, pending)
                return

        log.info(
            "message received: author=%s channel=%s len=%d",  # no content: logs outlive chats
            message.author.id, getattr(message.channel, "id", "?"), len(text),
        )
        handled = await self._handle_command_message(message, text)
        if handled:
            return

        await self._handle_chat_message(
            message,
            text,
            memory_scope="private",
        )

    def _pending_feedback_for(self, message: discord.Message) -> dict[str, Any] | None:
        """The answer this message is a note on: after a 👎, the person's next
        message in a DM, or in a channel a reply to the answer or the ask (or
        one that mentions the bot)."""
        pending = self.pending_feedback.peek(message.channel.id, message.author.id, time.monotonic())
        if pending is None or message.guild is None:
            return pending
        replied_to = getattr(message.reference, "message_id", None)
        if replied_to in pending["reply_ids"] or (self.user is not None and self.user in message.mentions):
            return pending
        return None

    async def _handle_feedback_note(
        self, message: discord.Message, text: str, answer: dict[str, Any]
    ) -> None:
        await self._enqueue_chat_request(
            PendingChatRequest(
                actor_id=self._actor_id(message.author.id),
                user_key=self._user_key(message.author.id),
                session_key=answer["session_key"],
                message_text=text,
                memory_scope=answer["memory_scope"],
                target_user_id=answer["target_user_id"],
                discord_message=message,
                display_name=message.author.display_name,
                channel_kind=answer["channel_kind"],
                channel_label=answer["channel_label"],
                feedback="down",
            )
        )

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """A 👎 on one of our answers: keep the rating for the owner, ask what
        missed, and take the person's reply as feedback on that answer."""
        if self.user is None or payload.user_id == self.user.id:
            return
        if not fb.is_thumbs_down(str(payload.emoji)):
            return
        if payload.message_author_id is not None and payload.message_author_id != self.user.id:
            return
        if payload.member is not None and payload.member.bot:
            return
        channel = self.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(payload.channel_id)
            except discord.HTTPException:
                return
        if not self._channel_allowed(channel):
            return
        answer = self.answers.get(payload.message_id)
        if answer is None:
            # Answered before a restart: our reply to someone's message counts;
            # a post (pulse, team item) does not.
            try:
                sent = await channel.fetch_message(payload.message_id)
            except discord.HTTPException:
                return
            if sent.author.id != self.user.id or sent.reference is None:
                return
            kind, label = self._channel_kind_label(channel)
            answer = {
                "session_key": self._session_key_for_channel(user_id=payload.user_id, channel=channel),
                "memory_scope": "private", "target_user_id": None,
                "channel_kind": kind, "channel_label": label,
            }
        display = payload.member.display_name if payload.member is not None else ""
        try:
            await self.api.record_feedback(
                actor_id=self._actor_id(payload.user_id), user_key=self._user_key(payload.user_id),
                session_key=answer["session_key"], display_name=display,
                channel_label=answer["channel_label"],
            )
        except RuntimeError:
            log.warning("feedback record failed", exc_info=True)
        ask_text = fb.FEEDBACK_ASK if payload.guild_id is None else f"<@{payload.user_id}> {fb.FEEDBACK_ASK}"
        try:
            ask = await channel.send(
                ask_text,
                reference=channel.get_partial_message(payload.message_id).to_reference(fail_if_not_exists=False),
                allowed_mentions=self.safe_mentions,
            )
        except discord.HTTPException:
            log.warning("feedback ask failed", exc_info=True)
            return
        self.pending_feedback.expect(
            channel.id, payload.user_id,
            {**answer, "reply_ids": {payload.message_id, ask.id}}, time.monotonic(),
        )

    def _observation_eligible(self, channel: discord.abc.MessageableChannel) -> bool:
        """Observe only channels someone explicitly listed — never hoover a
        whole server just because the allowlist is empty (= all allowed)."""
        if not self.config.observe_channels or not self.config.group_sessions:
            return False
        if self._in_team_channel(channel):
            return True
        channel_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        explicit = self.config.allowed_channel_ids | self.config.auto_reply_channel_ids
        return channel_id in explicit or parent_id in explicit

    async def _maybe_observe_message(self, message: discord.Message, raw_text: str) -> None:
        if not self._observation_eligible(message.channel):
            return
        text = normalize_text(self._resolve_mentions(message, raw_text))
        if not text:
            return
        try:
            await self.api.observe(
                actor_id=self._actor_id(message.author.id),
                user_key=self._user_key(message.author.id),
                session_key=self._session_key_for_channel(
                    user_id=message.author.id,
                    channel=message.channel,
                ),
                message=text,
                display_name=message.author.display_name,
            )
        except Exception:
            log.exception("failed to observe channel message author=%s", message.author.id)

    async def _handle_relay(self, message: discord.Message, relay: dict[str, Any]) -> None:
        """Answer a relayed ASK from a trusted mybot, as the asking human
        (teammate view), in public. Loop guards: only ASKs are answered (an
        ANSWER never is), only when it mentions us, and our reply is tagged as
        an ANSWER — so no bot-to-bot loop forms (app/relay_protocol.py)."""
        if self.user is None or self.user not in message.mentions:
            return
        # The sending bot only CLAIMS who is asking, so the claim is namespaced
        # under that bot: it can never equal the owner (or anyone local) and
        # always gets a teammate's view — even "actor=<owner id>".
        actor_id = relay_protocol.relay_actor(str(message.author.id), relay["actor_id"])
        question = normalize_text(self._resolve_mentions(message, self._strip_bot_mentions(relay["body"])))[:4000]
        if not actor_id or not question:
            return
        if not self.relay_limiter.allow(str(message.author.id), time.monotonic()):
            log.warning("relay rate limit: dropping ask id=%s from bot %s", relay["id"], message.author.id)
            return
        guild_id = getattr(message.guild, "id", "dm")
        try:
            async with message.channel.typing():
                result = await self.api.chat(
                    actor_id=actor_id,
                    user_key=f"discord-user-{actor_id}",
                    # Per-asker relay session, separate from that human's own
                    # conversations with their own bot.
                    session_key=f"relay-{guild_id}-{actor_id}",
                    message=question,
                    memory_scope="private",
                    display_name=relay.get("name") or "",
                    channel_kind="group",
                    channel_label=self._channel_kind_label(message.channel)[1],
                )
            answer = result.get("text") or "(empty response)"
        except Exception as exc:
            log.exception("relay answer failed id=%s actor=%s", relay["id"], actor_id)
            answer = f"(couldn't answer: {exc})"
        # A reply to the ask, tagged as an ANSWER with the ask's id; the
        # trailer goes on the last chunk only.
        chunks = split_for_discord(relay_protocol.neutralize(answer), limit=1800)
        chunks[-1] += relay_protocol.trailer("discord", "ans", relay["id"])
        for index, chunk in enumerate(chunks):
            kwargs: dict[str, Any] = {"allowed_mentions": self.safe_mentions}
            if index == 0:
                kwargs["reference"] = message.to_reference(fail_if_not_exists=False)
            await message.channel.send(chunk, **kwargs)

    async def _handle_command_message(self, message: discord.Message, text: str) -> bool:
        if text.lower() in {"!new", "!reset"}:
            await self._handle_message_reset(message)
            return True

        if text.lower() == "!sources":
            await self._handle_sources(message)
            return True

        iam_name = command_argument(text, "!iam")
        if iam_name is not None:
            if not iam_name:
                await self._send_channel_text(
                    message.channel, "Usage: `!iam <your name>`", reference=message,
                )
                return True
            try:
                result = await self.api.set_owner_identity(
                    actor_id=self._actor_id(message.author.id),
                    display_name=iam_name,
                )
                name = (result.get("identity") or {}).get("display_name") or iam_name
                await self._send_channel_text(
                    message.channel, f"Got it — I'll call you **{name}**.", reference=message,
                )
            except RuntimeError as exc:
                await self._send_channel_text(
                    message.channel, f"Couldn't set that: {exc}", reference=message,
                )
            return True

        remember_shared = command_argument(text, "!remember-shared")
        if remember_shared is not None:
            if not remember_shared:
                await self._send_channel_text(
                    message.channel,
                    "Usage: `!remember-shared <note>`",
                    reference=message,
                )
                return True
            await self._handle_promote(message, scope="shared", note=remember_shared)
            return True

        remember_private = command_argument(text, "!remember")
        if remember_private is not None:
            if not remember_private:
                await self._send_channel_text(
                    message.channel,
                    "Usage: `!remember <note>`",
                    reference=message,
                )
                return True
            await self._handle_promote(message, scope="private", note=remember_private)
            return True

        shared_question = command_argument(text, "!team")
        if shared_question is not None:
            if not shared_question:
                await self._send_channel_text(
                    message.channel,
                    "Usage: `!team <question>`",
                    reference=message,
                )
                return True
            await self._handle_chat_message(
                message,
                shared_question,
                memory_scope="shared",
            )
            return True

        if text.lower().startswith("!ask"):
            await self._handle_target_user_chat(message, text)
            return True

        return False

    async def _handle_chat_message(
        self,
        message: discord.Message,
        text: str,
        *,
        memory_scope: str,
        target_user_id: str | None = None,
    ) -> None:
        session_key = self._session_key_for_channel(
            user_id=message.author.id,
            channel=message.channel,
        )
        channel_kind, channel_label = self._channel_kind_label(message.channel)
        await self._enqueue_chat_request(
            PendingChatRequest(
                actor_id=self._actor_id(message.author.id),
                user_key=self._user_key(message.author.id),
                session_key=session_key,
                message_text=text,
                memory_scope=memory_scope,
                target_user_id=target_user_id,
                discord_message=message,
                display_name=message.author.display_name,
                channel_kind=channel_kind,
                channel_label=channel_label,
            )
        )

    async def _handle_target_user_chat(self, message: discord.Message, text: str) -> None:
        if self.user is None:
            return
        targets = [member for member in message.mentions if member.id != self.user.id]
        if not targets:
            await self._send_channel_text(
                message.channel,
                "Usage: `!ask @user <question>`",
                reference=message,
            )
            return

        target = targets[0]
        cleaned = re.sub(rf"^!ask\s+<@!?{target.id}>\s*", "", text, count=1, flags=re.IGNORECASE).strip()
        if not cleaned:
            await self._send_channel_text(
                message.channel,
                "Usage: `!ask @user <question>`",
                reference=message,
            )
            return

        await self._handle_chat_message(
            message,
            cleaned,
            memory_scope="target_user",
            target_user_id=str(target.id),
        )

    def _chat_buffer_key(self, request: PendingChatRequest) -> str:
        # actor_id keeps coalescing per-author: in a shared channel session two
        # people's near-simultaneous messages must not fold into one request.
        return "|".join(
            [
                request.session_key,
                request.actor_id,
                request.memory_scope,
                request.target_user_id or "",
                request.feedback,
            ]
        )

    async def _enqueue_chat_request(self, request: PendingChatRequest) -> None:
        key = self._chat_buffer_key(request)
        buffer = self.chat_buffers.get(key)
        if buffer is None:
            buffer = ChatRequestBuffer(requests=[])
            self.chat_buffers[key] = buffer
        buffer.requests.append(request)
        buffer.version += 1
        if buffer.task is None or buffer.task.done():
            buffer.task = asyncio.create_task(self._chat_buffer_worker(key))

    async def _chat_buffer_worker(self, key: str) -> None:
        try:
            while True:
                buffer = self.chat_buffers.get(key)
                if buffer is None:
                    return

                delay = max(0.0, self.config.message_coalesce_seconds)
                if delay:
                    while True:
                        version = buffer.version
                        await asyncio.sleep(delay)
                        if buffer.version == version:
                            break

                requests = list(buffer.requests)
                buffer.requests.clear()
                if not requests:
                    return

                await self._send_batched_chat_request(requests)
                if not buffer.requests:
                    return
        finally:
            buffer = self.chat_buffers.get(key)
            if buffer is not None and buffer.task is asyncio.current_task():
                if buffer.requests:
                    buffer.task = asyncio.create_task(self._chat_buffer_worker(key))
                else:
                    self.chat_buffers.pop(key, None)

    async def _send_batched_chat_request(self, requests: list[PendingChatRequest]) -> None:
        if not requests:
            return
        target = requests[-1]
        combined_message = self._combined_chat_message(requests)
        log.info(
            "chat request: user=%s session=%s batched=%d chars=%d",
            target.user_key, target.session_key, len(requests), len(combined_message),
        )
        try:
            if target.discord_message is not None:
                async with target.discord_message.channel.typing():
                    response = await self._call_chat(target, combined_message)
            else:
                response = await self._call_chat(target, combined_message)
            text = response.get("text") or "(empty response)"
            await self._send_chat_response(target, text)
            self.follow_ups.drop(self._follow_up_key(target))
            log.info("chat reply sent: user=%s reply_chars=%d", target.user_key, len(text))
        except Exception as exc:  # never leave a message silently unanswered
            log.exception(
                "chat request failed: user=%s session=%s", target.user_key, target.session_key
            )
            later = ""
            where = self._follow_up_where(target)
            if where:
                self.follow_ups.add(self._follow_up_key(target),
                                    {"ask": self._chat_kwargs(target, combined_message), **where})
                later = " I'll follow up here once I can."
            try:
                await self._send_chat_error(
                    target, f"Sorry — I couldn't answer that. {exc}{later}"
                )
            except Exception:
                log.exception("failed to deliver error reply to Discord")
            await self._acknowledge_folded_interactions(
                requests[:-1],
                "This message was folded into a combined request, but the request failed.",
            )

    async def _call_chat(self, target: "PendingChatRequest", combined_message: str) -> dict[str, Any]:
        return await self.api.chat(**self._chat_kwargs(target, combined_message))

    @staticmethod
    def _chat_kwargs(target: "PendingChatRequest", combined_message: str) -> dict[str, Any]:
        return dict(
            actor_id=target.actor_id,
            user_key=target.user_key,
            session_key=target.session_key,
            message=combined_message,
            memory_scope=target.memory_scope,
            target_user_id=target.target_user_id,
            return_sources=False,
            display_name=target.display_name,
            channel_kind=target.channel_kind,
            channel_label=target.channel_label,
            feedback=target.feedback,
        )

    # -- following up on failed answers -------------------------------------

    @staticmethod
    def _follow_up_key(target: "PendingChatRequest") -> str:
        channel = target.discord_message.channel.id if target.discord_message is not None else (
            target.interaction.channel_id if target.interaction is not None else "")
        return f"{channel}:{target.session_key}"

    @staticmethod
    def _follow_up_where(target: "PendingChatRequest") -> dict[str, Any] | None:
        """Where a late answer goes: the channel, the message it answers, who asked."""
        if target.discord_message is not None:
            m = target.discord_message
            return {"channel_id": m.channel.id, "message_id": m.id, "user_id": m.author.id,
                    "is_dm": isinstance(m.channel, discord.DMChannel)}
        if target.interaction is not None and target.interaction.channel_id:
            i = target.interaction
            return {"channel_id": i.channel_id, "message_id": None, "user_id": i.user.id,
                    "is_dm": i.guild_id is None}
        return None

    async def _follow_up_loop(self) -> None:
        """Ask again the questions whose answer failed; post each answer where
        it was asked, replying to the question and mentioning the asker."""
        await self.wait_until_ready()
        while not self.is_closed():
            await asyncio.sleep(60)
            try:
                for key, item in self.follow_ups.due():
                    if item.get("expired"):
                        log.warning("gave up following up %s after a day", key)
                        continue
                    try:
                        result = await self.api.chat(**item["ask"])
                    except Exception as exc:
                        log.info("follow-up %s still failing: %s", key, exc)
                        self.follow_ups.failed_again(key)
                        continue
                    channel = self.get_channel(int(item["channel_id"])) or await self.fetch_channel(int(item["channel_id"]))
                    mention = "" if item.get("is_dm") else f"<@{item.get('user_id')}>"
                    text = follow_up_note(mention) + relay_protocol.neutralize(str(result.get("text") or "(empty response)"))
                    reference = (discord.MessageReference(message_id=int(item["message_id"]), channel_id=channel.id,
                                                          fail_if_not_exists=False)
                                 if item.get("message_id") else None)
                    # Only the asker is pinged, nobody else a reply might name.
                    ping = discord.AllowedMentions(users=[discord.Object(id=int(item["user_id"]))], everyone=False, roles=False)
                    for index, chunk in enumerate(split_for_discord(text)):
                        kwargs: dict[str, Any] = {"allowed_mentions": ping}
                        if reference is not None and index == 0:
                            kwargs["reference"] = reference
                        await channel.send(chunk, **kwargs)
                    self.follow_ups.drop(key)
                    log.info("followed up %s", key)
            except Exception as exc:  # keep the loop alive
                log.warning("follow-up loop: %s", exc)
        if len(requests) > 1:
            await self._acknowledge_folded_interactions(
                requests[:-1],
                "I folded this into the combined response.",
            )

    def _combined_chat_message(self, requests: list[PendingChatRequest]) -> str:
        if len(requests) == 1:
            return requests[0].message_text
        lines = ["The user sent these messages in sequence. Answer them together.", ""]
        for index, request in enumerate(requests, start=1):
            lines.append(f"{index}. {request.message_text}")
        return "\n".join(lines)

    async def _send_chat_response(self, request: PendingChatRequest, text: str) -> None:
        text = relay_protocol.neutralize(text)
        sent: list[Any] = []
        if request.interaction is not None:
            sent = await self._send_interaction_text(request.interaction, text)
        elif request.discord_message is not None:
            sent = await self._send_channel_text(
                request.discord_message.channel,
                text,
                reference=request.discord_message,
            )
        answer = {
            "session_key": request.session_key, "memory_scope": request.memory_scope,
            "target_user_id": request.target_user_id, "channel_kind": request.channel_kind,
            "channel_label": request.channel_label,
        }
        for message in sent:
            if message is not None:
                self.answers.add(message.id, answer)

    async def _send_chat_error(self, request: PendingChatRequest, text: str) -> None:
        if request.interaction is not None:
            await request.interaction.followup.send(
                text,
                allowed_mentions=self.safe_mentions,
            )
            return
        if request.discord_message is not None:
            await request.discord_message.channel.send(
                text,
                reference=request.discord_message.to_reference(fail_if_not_exists=False),
                allowed_mentions=self.safe_mentions,
            )

    async def _acknowledge_folded_interactions(
        self,
        requests: list[PendingChatRequest],
        text: str,
    ) -> None:
        for request in requests:
            if request.interaction is None:
                continue
            try:
                await request.interaction.followup.send(
                    text,
                    allowed_mentions=self.safe_mentions,
                )
            except discord.HTTPException:
                pass

    async def _handle_promote(self, message: discord.Message, *, scope: str, note: str) -> None:
        try:
            record = await self.api.promote_memory(
                actor_id=self._actor_id(message.author.id),
                scope=scope,
                text=note,
            )
        except RuntimeError as exc:
            await self._send_channel_text(
                message.channel,
                f"Memory promote failed: {exc}",
                reference=message,
            )
            return

        memory = record.get("memory", {})
        await self._send_channel_text(
            message.channel,
            (
                f"Stored {scope} memory: {memory.get('title') or 'note'}"
            ),
            reference=message,
        )

    async def _handle_sources(self, message: discord.Message) -> None:
        try:
            result = await self.api.session_history(
                user_key=self._user_key(message.author.id),
                session_key=self._session_key_for_channel(
                    user_id=message.author.id,
                    channel=message.channel,
                ),
                limit=30,
            )
        except RuntimeError as exc:
            await self._send_channel_text(
                message.channel,
                f"Could not fetch sources: {exc}",
                reference=message,
            )
            return

        history = result.get("history", [])
        last_sources: list[dict[str, Any]] = []
        for entry in reversed(history):
            if entry.get("role") == "assistant":
                meta = entry.get("meta", {})
                if isinstance(meta, dict):
                    last_sources = meta.get("sources", []) or []
                break

        if not last_sources:
            await self._send_channel_text(
                message.channel,
                "No stored grounding sources for the last assistant reply in this session.",
                reference=message,
            )
            return

        lines = ["Last grounding sources:"]
        for source in last_sources:
            label = (
                f"- [{source.get('scope', 'unknown')}][{source.get('source_type', 'unknown')}] "
                f"{source.get('title', 'source')}"
            )
            score = source.get("match_score")
            if score is not None:
                label += f" (score {score})"
            preview = source.get("text_preview")
            if preview:
                label += f": {preview}"
            lines.append(label)

        await self._send_channel_text(
            message.channel,
            "\n".join(lines),
            reference=message,
        )

    def _interaction_allowed(self, interaction: discord.Interaction) -> bool:
        channel = interaction.channel
        if channel is None:
            return True
        return self._channel_allowed(channel)

    def _channel_allowed(self, channel: discord.abc.MessageableChannel) -> bool:
        if getattr(channel, "guild", None) is None or self._in_team_channel(channel):
            return True
        if not self.config.allowed_channel_ids:
            return True

        channel_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        return (
            channel_id in self.config.allowed_channel_ids
            or parent_id in self.config.allowed_channel_ids
        )

    def _is_auto_reply_channel(self, channel: discord.abc.MessageableChannel) -> bool:
        channel_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        return (
            channel_id in self.config.auto_reply_channel_ids
            or parent_id in self.config.auto_reply_channel_ids
        )

    def _should_reply_in_guild_message(self, message: discord.Message) -> bool:
        if self._is_auto_reply_channel(message.channel):
            return True
        if not self.config.require_mention_in_guilds:
            return True
        assert self.user is not None
        return self.user in message.mentions

    def _strip_bot_mentions(self, text: str) -> str:
        assert self.user is not None
        pattern = rf"<@!?{self.user.id}>"
        return re.sub(pattern, " ", text)

    def _user_key(self, user_id: int) -> str:
        return f"discord-user-{user_id}"

    def _actor_id(self, user_id: int) -> str:
        return str(user_id)

    def _interaction_age_seconds(self, interaction: discord.Interaction) -> float:
        created_at = interaction.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - created_at).total_seconds())

    def _session_key_for_channel(self, *, user_id: int, channel: discord.abc.MessageableChannel | None) -> str:
        if channel is None:
            return f"discord-unknown-user-{user_id}"
        guild = getattr(channel, "guild", None)
        if guild is None:
            return f"discord-dm-user-{user_id}"
        channel_id = getattr(channel, "id", 0)
        kind = "thread" if isinstance(channel, discord.Thread) else "channel"
        if self.config.group_sessions:
            # One shared conversation per channel: everyone's messages and the
            # bot's replies form a single attributed transcript.
            return f"discord-guild-{guild.id}-{kind}-{channel_id}"
        return f"discord-guild-{guild.id}-{kind}-{channel_id}-user-{user_id}"

    def _channel_kind_label(self, channel: discord.abc.MessageableChannel | None) -> tuple[str, str]:
        guild = getattr(channel, "guild", None)
        if channel is None or guild is None:
            return "dm", ""
        name = getattr(channel, "name", "") or str(getattr(channel, "id", ""))
        return "group", f"#{name} ({guild.name})"

    def _resolve_mentions(self, message: discord.Message, text: str) -> str:
        """Replace raw <@id> mention tokens with @DisplayName so the model and
        the stored transcript read like human conversation."""
        for member in message.mentions:
            text = re.sub(rf"<@!?{member.id}>", f"@{member.display_name}", text)

        def other(match: re.Match) -> str:
            # Mentions sent without a ping aren't in message.mentions.
            uid = int(match.group(1))
            guild = message.guild
            member = (guild.get_member(uid) if guild else None) or self.get_user(uid)
            return f"@{member.display_name}" if member else match.group(0)

        return re.sub(r"<@!?(\d+)>", other, text)

    async def _handle_message_reset(self, message: discord.Message) -> None:
        try:
            await self.api.reset_session(
                user_key=self._user_key(message.author.id),
                session_key=self._session_key_for_channel(
                    user_id=message.author.id,
                    channel=message.channel,
                ),
            )
        except RuntimeError as exc:
            await message.channel.send(
                f"Session reset failed: {exc}",
                reference=message.to_reference(fail_if_not_exists=False),
                allowed_mentions=self.safe_mentions,
            )
            return

        await self._send_channel_text(
            message.channel,
            "Started a fresh session for this Discord context.",
            reference=message,
        )

    async def _send_channel_text(
        self,
        channel: discord.abc.Messageable,
        text: str,
        *,
        reference: discord.Message | None = None,
    ) -> list[discord.Message]:
        sent: list[discord.Message] = []
        for index, chunk in enumerate(split_for_discord(text)):
            kwargs: dict[str, Any] = {"allowed_mentions": self.safe_mentions}
            if reference is not None and index == 0:
                kwargs["reference"] = reference.to_reference(fail_if_not_exists=False)
            sent.append(await channel.send(chunk, **kwargs))
        return sent

    async def _send_with_figures(
        self, channel: discord.abc.Messageable, text: str, figures: dict[str, str]
    ) -> None:
        """Text with `![caption](figure:name)` lines: each figure goes out as
        an attachment (captioned) where its line was, the text around it as
        usual. A figure the server didn't hand over becomes its caption."""
        pos = 0
        for match in pulse_figures.FIGURE_RE.finditer(text):
            before = text[pos:match.start()].strip()
            if before:
                await self._send_channel_text(channel, before)
            caption, path = match.group(1).strip(), figures.get(match.group(2)) or ""
            if path and os.path.isfile(path):
                await channel.send(f"-# {caption}" if caption else None, file=discord.File(path),
                                   allowed_mentions=self.safe_mentions)
            elif caption:
                await self._send_channel_text(channel, f"*Figure: {caption}*")
            pos = match.end()
        rest = text[pos:].strip()
        if rest:
            await self._send_channel_text(channel, rest)

    async def _send_interaction_text(
        self,
        interaction: discord.Interaction,
        text: str,
    ) -> list[Any]:
        sent: list[Any] = []
        for chunk in split_for_discord(text):
            sent.append(await interaction.followup.send(
                chunk,
                allowed_mentions=self.safe_mentions,
                wait=True,
            ))
        return sent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--chatbot-base-url",
        default=os.environ.get("CHATBOT_BASE_URL", "http://127.0.0.1:8788"),
    )
    parser.add_argument(
        "--request-timeout-seconds",
        type=int,
        # Generous: hard questions can take minutes, and the server finishes
        # the answer either way, so giving up early only loses it.
        default=int(os.environ.get("CHATBOT_REQUEST_TIMEOUT_SECONDS", "900")),
    )
    return parser.parse_args()


def load_config(args: argparse.Namespace) -> BridgeConfig:
    discord_bot_token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not discord_bot_token:
        raise SystemExit("DISCORD_BOT_TOKEN is required")

    allowed_channel_ids = parse_id_set(
        os.environ.get("DISCORD_ALLOWED_CHANNEL_IDS", ""),
        label="DISCORD_ALLOWED_CHANNEL_IDS",
    )
    auto_reply_channel_ids = parse_id_set(
        os.environ.get("DISCORD_AUTO_REPLY_CHANNEL_IDS", ""),
        label="DISCORD_AUTO_REPLY_CHANNEL_IDS",
    )
    raw_max_output_tokens = os.environ.get("DISCORD_MAX_OUTPUT_TOKENS", "").strip()
    raw_command_guild_id = os.environ.get("DISCORD_COMMAND_GUILD_ID", "").strip()
    raw_message_coalesce_seconds = os.environ.get("DISCORD_MESSAGE_COALESCE_SECONDS", "1.25").strip()

    try:
        max_output_tokens = int(raw_max_output_tokens) if raw_max_output_tokens else None
    except ValueError as exc:
        raise SystemExit("DISCORD_MAX_OUTPUT_TOKENS must be an integer") from exc

    try:
        command_guild_id = int(raw_command_guild_id) if raw_command_guild_id else None
    except ValueError as exc:
        raise SystemExit("DISCORD_COMMAND_GUILD_ID must be an integer") from exc

    try:
        message_coalesce_seconds = float(raw_message_coalesce_seconds)
    except ValueError as exc:
        raise SystemExit("DISCORD_MESSAGE_COALESCE_SECONDS must be a number") from exc

    return BridgeConfig(
        discord_bot_token=discord_bot_token,
        chatbot_base_url=args.chatbot_base_url,
        allowed_channel_ids=allowed_channel_ids,
        auto_reply_channel_ids=auto_reply_channel_ids,
        require_mention_in_guilds=env_bool("DISCORD_REQUIRE_MENTION_IN_GUILDS", True),
        enable_message_content=env_bool("DISCORD_ENABLE_MESSAGE_CONTENT", True),
        use_trajectory_memory=env_bool("DISCORD_USE_TRAJECTORY_MEMORY", True),
        request_timeout_seconds=args.request_timeout_seconds,
        max_output_tokens=max_output_tokens,
        command_guild_id=command_guild_id,
        message_coalesce_seconds=max(0.0, message_coalesce_seconds),
        group_sessions=env_bool("DISCORD_GROUP_SESSIONS", True),
        observe_channels=env_bool("DISCORD_OBSERVE_CHANNELS", True),
        set_guild_nickname=env_bool("DISCORD_SET_GUILD_NICKNAME", True),
        sibling_bot_ids=parse_id_set(
            os.environ.get("MYBOT_SIBLING_BOT_IDS", ""), label="MYBOT_SIBLING_BOT_IDS"
        ),
    )


def main() -> None:
    args = parse_args()
    config = load_config(args)
    api = ChatbotApi(config)
    client = DiscordBridgeClient(config, api)
    client.run(config.discord_bot_token, reconnect=True)


if __name__ == "__main__":
    main()
