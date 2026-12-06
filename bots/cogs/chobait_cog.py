"""
ChoBait — honeypot channel that removes spam bots the moment they post in it.

Staff run /chobait to pick a trap channel. A pinned warning tells real members not to
post there; anything else that posts (in practice, compromised accounts and spam bots
blasting every channel) is DM'd, then softbanned/banned/kicked, and the action is logged.

  /chobait           set the honeypot channel(s), log channel, action, exempt roles, options
  /chobait-messages  edit the pinned warning, the DM, and the log message

Settings are per server, stored as JSON in the `settings` table under `chobait:<guild_id>`.
Server owner, administrators, Manage Server/Manage Messages holders, exempt roles and bots
are never actioned. A post by one of them is logged instead.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.database import connect_db
from utils import settings_store

logger = logging.getLogger("ChoBait")

SETTING_PREFIX = "chobait:"
MAX_CHANNELS = 3
DELETE_SECONDS = 3600          # softban/ban wipe the last hour of the spammer's messages
DEDUPE_SECONDS = 30            # one action per user per burst, however many channels they hit
REFRESH_SECONDS = 15           # how soon a change made directly in the DB takes effect
COLOR_WARN = 0xED4245
COLOR_LOG = 0xFEE75C
COLOR_OK = 0x57F287

ACTIONS = {
    "softban": ("Softban (kick + wipe last hour of messages)", "softbanned", "🧹"),
    "ban": ("Ban (permanent + wipe last hour of messages)", "banned", "🔨"),
    "kick": ("Kick (removes them, messages stay)", "kicked", "👢"),
    "disabled": ("Disabled (log only, no action)", "flagged", "⏸️"),
}

OPTIONS = {
    "no_dm": "Don't DM the user before acting",
    "no_warning": "Don't post a pinned warning in the channel",
    "forward": "Forward the triggering message to the log channel",
    "reinvite": "Add a rejoin invite to the DM (softban / kick only)",
}

DEFAULT_WARNING = (
    "## ⚠️ DO NOT SEND MESSAGES IN THIS CHANNEL\n"
    "This channel is used to catch spam bots. Any message sent here will result in being "
    "**{{action:text}}**.\n\n"
    "If you're a real member, just ignore this channel. 💙"
)
DEFAULT_DM = (
    "## 🪤 ChoBait triggered\n"
    "You were **{{action:text}}** from **{{server:name}}** for sending a message in "
    "{{honeypot:channel:link}}, a channel that only spam bots post in.\n\n"
    "If you didn't send it, your account may be compromised: change your password and "
    "enable 2FA (https://support.discord.com/hc/en-us/articles/24160905919511)."
)
DEFAULT_LOG = (
    "{{user:mention}} was **{{action:text}}** for triggering the honeypot in "
    "{{honeypot:channel:mention}}.\n"
    "-# ID {{user:id}} · created {{user:created}} · joined {{member:joined}} · "
    "total catches {{honeypot:moderation-count}}"
)

TRAP_IMAGE = "https://cdn.jsdelivr.net/gh/jdecked/twemoji@15.1.0/assets/72x72/1faa4.png"   # 🪤
COUNTER_LABEL = {"softban": "Kicks", "ban": "Bans", "kick": "Kicks", "disabled": "Caught"}

MESSAGE_LIMITS = {"warning": (25, 1500), "dm": (25, 1000), "log": (25, 500)}


# ─── Config storage ───────────────────────────────────────────────────────────

def _default_config() -> dict[str, Any]:
    return {
        "channels": [],            # honeypot channel ids
        "log_channel": None,
        "action": "ban",
        "exempt_roles": [],
        "options": [],
        "messages": {"warning": "", "dm": "", "log": ""},   # "" = default
        "warning_messages": {},    # channel id -> pinned warning message id
        "count": 0,
    }


def _normalize(raw: dict | None) -> dict[str, Any]:
    cfg = _default_config()
    if isinstance(raw, dict):
        for key in cfg:
            if key in raw and raw[key] is not None:
                cfg[key] = raw[key]
        cfg["messages"] = {**_default_config()["messages"], **(raw.get("messages") or {})}
    if cfg["action"] not in ACTIONS:
        cfg["action"] = "ban"
    cfg["channels"] = [int(c) for c in cfg["channels"]][:MAX_CHANNELS]
    cfg["exempt_roles"] = [int(r) for r in cfg["exempt_roles"]]
    cfg["options"] = [o for o in cfg["options"] if o in OPTIONS]
    cfg["warning_messages"] = {str(k): int(v) for k, v in (cfg["warning_messages"] or {}).items()}
    cfg["count"] = int(cfg["count"] or 0)
    return cfg


def load_all_configs() -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    with connect_db() as conn:
        rows = settings_store.with_prefix(conn, SETTING_PREFIX)
    for key, value in rows.items():
        try:
            out[int(str(key)[len(SETTING_PREFIX):])] = _normalize(json.loads(value))
        except (ValueError, TypeError) as exc:
            logger.warning("[ChoBait] Skipping bad config %s: %s", key, exc)
    return out


def load_config(guild_id: int) -> dict[str, Any]:
    """One server's config straight from the DB (defaults if it has none)."""
    with connect_db() as conn:
        value = settings_store.get(conn, f"{SETTING_PREFIX}{guild_id}")
    if not value:
        return _default_config()
    try:
        return _normalize(json.loads(value))
    except (ValueError, TypeError) as exc:
        logger.warning("[ChoBait] Bad config for %s, using defaults: %s", guild_id, exc)
        return _default_config()


def save_config(guild_id: int, cfg: dict[str, Any]) -> None:
    with connect_db() as conn:
        settings_store.put(conn, f"{SETTING_PREFIX}{guild_id}", json.dumps(cfg, separators=(",", ":")))
        conn.commit()


# ─── Message templates ────────────────────────────────────────────────────────

def message_text(cfg: dict[str, Any], kind: str) -> str:
    custom = (cfg.get("messages") or {}).get(kind) or ""
    return custom or {"warning": DEFAULT_WARNING, "dm": DEFAULT_DM, "log": DEFAULT_LOG}[kind]


def render(template: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", value)
    return template


def _ts(dt) -> str:
    return discord.utils.format_dt(dt, "R") if dt else "unknown"


def placeholder_values(cfg: dict[str, Any], guild: discord.Guild, user: discord.abc.User,
                       channel: discord.abc.GuildChannel | None, invite_url: str = "") -> dict[str, str]:
    member = user if isinstance(user, discord.Member) else None
    roles = [r.mention for r in (member.roles[1:] if member else [])]
    return {
        "action:text": ACTIONS[cfg["action"]][1],
        "server:name": guild.name,
        "server:name:linked": f"[{guild.name}](https://discord.com/channels/{guild.id})",
        "honeypot:channel:link": channel.jump_url if channel else "the honeypot channel",
        "honeypot:channel:mention": channel.mention if channel else "#honeypot",
        "honeypot:moderation-count": str(cfg.get("count", 0)),
        "reinvite:link": invite_url,
        "user:mention": user.mention,
        "user:id": str(user.id),
        "user:name": user.name,
        "user:global-name": getattr(user, "global_name", None) or user.name,
        "user:created": _ts(user.created_at),
        "member:nickname": (member.nick if member and member.nick else "none"),
        "member:joined": _ts(member.joined_at if member else None),
        "member:roles": ", ".join(roles) or "none",
    }


def validate_message(kind: str, text: str) -> str | None:
    """Error text, or None when the custom message is fine ('' resets to default)."""
    if not text:
        return None
    low, high = MESSAGE_LIMITS[kind]
    if not low <= len(text) <= high:
        return f"The {kind} message must be {low}–{high} characters (it's {len(text)})."
    if kind == "log" and "{{user:mention}}" not in text and "{{user:id}}" not in text:
        return "The log message must include `{{user:mention}}` or `{{user:id}}` so you can tell who it was."
    return None


def is_exempt(member: discord.Member, cfg: dict[str, Any]) -> str | None:
    """Why this member is never actioned, or None."""
    if member.bot:
        return "bot"
    if member.id == member.guild.owner_id:
        return "server owner"
    perms = member.guild_permissions
    if perms.administrator:
        return "administrator"
    if perms.manage_guild or perms.manage_messages:
        return "moderator"
    exempt = set(cfg.get("exempt_roles") or [])
    if exempt and any(r.id in exempt for r in member.roles):
        return "exempt role"
    return None


def _warning_embed(cfg: dict[str, Any], guild: discord.Guild, channel: discord.TextChannel) -> discord.Embed:
    text = render(message_text(cfg, "warning"), placeholder_values(cfg, guild, guild.me, channel))
    embed = discord.Embed(description=text, color=COLOR_WARN)
    embed.set_thumbnail(url=TRAP_IMAGE)
    return embed


def counter_view(cfg: dict[str, Any]) -> discord.ui.View:
    """Greyed-out button under the warning showing how many spammers were caught."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=f"{COUNTER_LABEL[cfg['action']]}: {cfg.get('count', 0):,}",
                                    emoji="🪤", style=discord.ButtonStyle.secondary, disabled=True))
    return view


def _missing_perms(cfg: dict[str, Any], guild: discord.Guild) -> list[str]:
    me = guild.me
    problems: list[str] = []
    needed = {"softban": "ban_members", "ban": "ban_members", "kick": "kick_members"}.get(cfg["action"])
    if needed and not getattr(me.guild_permissions, needed):
        problems.append(f"I'm missing **{needed.replace('_', ' ').title()}**, so I can't act on spammers.")
    for cid in cfg["channels"]:
        ch = guild.get_channel(cid)
        if ch is None:
            problems.append(f"Honeypot channel `{cid}` no longer exists.")
            continue
        p = ch.permissions_for(me)
        if not p.view_channel:
            problems.append(f"I can't see {ch.mention}, so I won't notice posts there.")
        if "no_warning" not in cfg["options"] and not (p.send_messages and p.embed_links):
            problems.append(f"I can't post the warning in {ch.mention} (needs Send Messages + Embed Links).")
        if "no_warning" not in cfg["options"] and not p.manage_messages:
            problems.append(f"I can't pin the warning in {ch.mention} (needs Manage Messages).")
        if cfg["action"] in ("kick", "disabled") and not p.manage_messages:
            problems.append(f"I can't delete the spam in {ch.mention} (needs Manage Messages).")
    if "reinvite" in cfg["options"] and cfg["channels"]:
        ch = guild.get_channel(cfg["channels"][0])
        if ch and not ch.permissions_for(me).create_instant_invite:
            problems.append("Reinvite is on, but I can't create invites (needs Create Invite).")
    log = guild.get_channel(cfg["log_channel"]) if cfg["log_channel"] else None
    if cfg["log_channel"] and log is None:
        problems.append("The log channel no longer exists.")
    elif log is not None:
        p = log.permissions_for(me)
        if not (p.view_channel and p.send_messages and p.embed_links):
            problems.append(f"I can't post in {log.mention} (needs View, Send Messages, Embed Links).")
    return problems


def prune_channel(cfg: dict[str, Any], channel_id: int) -> bool:
    """Remove a channel id from the honeypots, log channel and warnings. True if it was there."""
    changed = False
    if channel_id in cfg["channels"]:
        cfg["channels"] = [c for c in cfg["channels"] if c != channel_id]
        changed = True
    if cfg["log_channel"] == channel_id:
        cfg["log_channel"] = None
        changed = True
    if cfg["warning_messages"].pop(str(channel_id), None) is not None:
        changed = True
    return changed


def can_read_content(cog) -> bool:
    bot = getattr(cog, "bot", None)
    return bool(bot and bot.intents.message_content)


# ─── Setup modals ─────────────────────────────────────────────────────────────

class SetupModal(discord.ui.Modal, title="🪤 ChoBait setup"):
    def __init__(self, cog: "ChoBaitCog", guild: discord.Guild, cfg: dict[str, Any]):
        super().__init__(timeout=600)
        self.cog = cog
        self.cfg = cfg

        current = [guild.get_channel(c) for c in cfg["channels"]]
        self.channels = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text],
            placeholder="Pick the trap channel(s)",
            min_values=1, max_values=MAX_CHANNELS, required=True,
            default_values=[c for c in current if c is not None],
        )
        log = guild.get_channel(cfg["log_channel"]) if cfg["log_channel"] else None
        self.log_channel = discord.ui.ChannelSelect(
            channel_types=[discord.ChannelType.text],
            placeholder="Where to report catches (recommended)",
            min_values=0, max_values=1, required=False,
            default_values=[log] if log else [],
        )
        self.action = discord.ui.Select(
            options=[discord.SelectOption(label=label, value=key, emoji=emoji, default=key == cfg["action"])
                     for key, (label, _, emoji) in ACTIONS.items()],
            min_values=1, max_values=1, required=True,
        )
        roles = [guild.get_role(r) for r in cfg["exempt_roles"]]
        self.exempt = discord.ui.RoleSelect(
            placeholder="Roles that are never actioned (optional)",
            min_values=0, max_values=10, required=False,
            default_values=[r for r in roles if r is not None],
        )
        # Without the Message Content intent Discord sends no text or attachments, so there's
        # nothing to forward. Keep the option out of the form rather than log empty messages.
        choices = {k: v for k, v in OPTIONS.items() if k != "forward" or can_read_content(cog)}
        self.options = discord.ui.Select(
            options=[discord.SelectOption(label=label, value=key, default=key in cfg["options"])
                     for key, label in choices.items()],
            min_values=0, max_values=len(choices), required=False,
        )
        self.add_item(discord.ui.Label(text="Honeypot channel", component=self.channels,
                                       description="Anyone who posts here gets actioned. Use a channel nobody needs."))
        self.add_item(discord.ui.Label(text="Log channel", component=self.log_channel))
        self.add_item(discord.ui.Label(text="Action", component=self.action))
        self.add_item(discord.ui.Label(text="Exempt roles", component=self.exempt,
                                       description="Owner, admins and moderators are always exempt."))
        self.add_item(discord.ui.Label(text="Options", component=self.options))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        cfg = self.cfg
        old_channels = set(cfg["channels"])
        cfg["channels"] = [c.id for c in self.channels.values]
        cfg["log_channel"] = self.log_channel.values[0].id if self.log_channel.values else None
        cfg["action"] = self.action.values[0]
        cfg["exempt_roles"] = [r.id for r in self.exempt.values]
        cfg["options"] = list(self.options.values)
        if cfg["log_channel"] in cfg["channels"]:
            await interaction.followup.send("❌ The log channel can't also be a honeypot channel.", ephemeral=True)
            return

        removed = old_channels - set(cfg["channels"])
        await self.cog.remove_warnings(guild, cfg, removed)
        await self.cog.sync_warnings(guild, cfg)
        await self.cog.store(guild.id, cfg, keep_count=True)

        channels = ", ".join(f"<#{c}>" for c in cfg["channels"])
        label, _, emoji = ACTIONS[cfg["action"]]
        log_text = f"<#{cfg['log_channel']}>" if cfg["log_channel"] else "none"
        lines = [
            f"**Honeypot:** {channels}",
            f"**Action:** {emoji} {label}",
            f"**Log channel:** {log_text}",
            f"**Exempt roles:** {', '.join(f'<@&{r}>' for r in cfg['exempt_roles']) or 'none'}",
            f"**Options:** {', '.join(OPTIONS[o] for o in cfg['options']) or 'none'}",
        ]
        problems = _missing_perms(cfg, guild)
        if problems:
            lines += ["", "**⚠️ Needs fixing:**", *(f"• {p}" for p in problems)]
        if cfg["action"] != "disabled":
            lines += ["", "-# Bots can only act on members whose top role is below the bot's own top role."]
        embed = discord.Embed(title="🪤 ChoBait is set", description="\n".join(lines),
                              color=COLOR_WARN if problems else COLOR_OK)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("[ChoBait] Setup failed: %s", error)
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send("❌ Couldn't save ChoBait settings. Check the bot log.", ephemeral=True)


class MessagesModal(discord.ui.Modal, title="🪤 ChoBait messages"):
    def __init__(self, cog: "ChoBaitCog", cfg: dict[str, Any]):
        super().__init__(timeout=900)
        self.cog = cog
        self.cfg = cfg
        msgs = cfg["messages"]
        self.warning = discord.ui.TextInput(
            label="Pinned warning (empty = default)", style=discord.TextStyle.paragraph,
            required=False, max_length=1500, default=msgs.get("warning") or None,
            placeholder="Placeholder: {{action:text}}",
        )
        self.dm = discord.ui.TextInput(
            label="DM to the user (empty = default)", style=discord.TextStyle.paragraph,
            required=False, max_length=1000, default=msgs.get("dm") or None,
            placeholder="{{action:text}} {{server:name}} {{honeypot:channel:link}} {{reinvite:link}} {{user:mention}}",
        )
        self.log = discord.ui.TextInput(
            label="Log message (empty = default)", style=discord.TextStyle.paragraph,
            required=False, max_length=500, default=msgs.get("log") or None,
            placeholder="Must include {{user:mention}} or {{user:id}}. Also {{user:name}} {{member:joined}} …",
        )
        self.add_item(self.warning)
        self.add_item(self.dm)
        self.add_item(self.log)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        new = {"warning": self.warning.value.strip(), "dm": self.dm.value.strip(), "log": self.log.value.strip()}
        errors = [e for k, v in new.items() if (e := validate_message(k, v))]
        if errors:
            await interaction.response.send_message("❌ " + "\n❌ ".join(errors), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        self.cfg["messages"] = new
        # Sync first: it may post a new warning, and that message id has to be saved too.
        await self.cog.sync_warnings(interaction.guild, self.cfg)
        await self.cog.store(interaction.guild.id, self.cfg, keep_count=True)
        reset = [k for k, v in new.items() if not v]
        note = f"\n-# Using the default for: {', '.join(reset)}." if reset else ""
        await interaction.followup.send(f"✅ ChoBait messages saved and the pinned warning updated.{note}", ephemeral=True)


# ─── Cog ──────────────────────────────────────────────────────────────────────

class ChoBaitCog(commands.Cog):
    """The DB is the source of truth. `self.configs` is only a snapshot, refreshed every
    REFRESH_SECONDS, that on_message uses to skip messages outside a honeypot without a
    query per message. Everything that acts or saves reads the row from the DB first."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.configs: dict[int, dict[str, Any]] = {}
        self._recent: dict[tuple[int, int], float] = {}
        self._lock = asyncio.Lock()

    async def cog_load(self) -> None:
        await self.reload()
        self.refresh_loop.start()

    async def cog_unload(self) -> None:
        self.refresh_loop.cancel()

    async def reload(self) -> None:
        try:
            configs = await asyncio.to_thread(load_all_configs)
        except Exception as exc:
            logger.error("[ChoBait] Could not load configs: %s", exc)
            return
        if len(configs) != len(self.configs):
            logger.info("[ChoBait] Loaded %d server config(s)", len(configs))
        self.configs = configs

    @tasks.loop(seconds=REFRESH_SECONDS)
    async def refresh_loop(self) -> None:
        await self.reload()

    @refresh_loop.before_loop
    async def _before_refresh(self) -> None:
        await self.bot.wait_until_ready()

    async def config(self, guild_id: int) -> dict[str, Any]:
        """This server's config, read from the DB now."""
        cfg = await asyncio.to_thread(load_config, guild_id)
        self.configs[guild_id] = cfg
        return json.loads(json.dumps(cfg))   # callers mutate their copy

    async def store(self, guild_id: int, cfg: dict[str, Any], keep_count: bool = False) -> None:
        async with self._lock:
            if keep_count:   # a modal edited an older copy; don't roll back catches made meanwhile
                current = await asyncio.to_thread(load_config, guild_id)
                cfg["count"] = current["count"]
            await asyncio.to_thread(save_config, guild_id, cfg)
            self.configs[guild_id] = cfg

    async def bump_count(self, guild_id: int) -> dict[str, Any]:
        """Add one catch to the DB row and return the updated config."""
        async with self._lock:
            cfg = await asyncio.to_thread(load_config, guild_id)
            cfg["count"] += 1
            await asyncio.to_thread(save_config, guild_id, cfg)
            self.configs[guild_id] = cfg
            return json.loads(json.dumps(cfg))

    # ── Pinned warnings ──

    async def sync_warnings(self, guild: discord.Guild, cfg: dict[str, Any]) -> None:
        """Post, edit or remove the pinned warning in each honeypot channel."""
        for cid in cfg["channels"]:
            channel = guild.get_channel(cid)
            if not isinstance(channel, discord.TextChannel):
                continue
            msg_id = cfg["warning_messages"].get(str(cid))
            existing = None
            if msg_id:
                try:
                    existing = await channel.fetch_message(msg_id)
                except discord.HTTPException:
                    existing = None
            try:
                if "no_warning" in cfg["options"]:
                    if existing:
                        await existing.delete()
                    cfg["warning_messages"].pop(str(cid), None)
                    continue
                embed = _warning_embed(cfg, guild, channel)
                if existing:
                    await existing.edit(embed=embed, view=counter_view(cfg))
                else:
                    existing = await channel.send(embed=embed, view=counter_view(cfg))
                    cfg["warning_messages"][str(cid)] = existing.id
                if not existing.pinned:
                    try:
                        await existing.pin(reason="ChoBait warning")
                    except discord.HTTPException:
                        pass
            except discord.HTTPException as exc:
                logger.warning("[ChoBait] Warning in #%s failed: %s", channel, exc)

    async def update_counters(self, guild: discord.Guild, cfg: dict[str, Any]) -> None:
        """Bump the count on each pinned warning (only the button changes)."""
        if "no_warning" in cfg["options"]:
            return
        for cid, msg_id in cfg["warning_messages"].items():
            channel = guild.get_channel(int(cid))
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.get_partial_message(msg_id).edit(view=counter_view(cfg))
                except discord.HTTPException as exc:
                    logger.debug("[ChoBait] Counter update in #%s failed: %s", channel, exc)

    async def remove_warnings(self, guild: discord.Guild, cfg: dict[str, Any], channel_ids) -> None:
        for cid in channel_ids:
            msg_id = cfg["warning_messages"].pop(str(cid), None)
            channel = guild.get_channel(cid)
            if msg_id and isinstance(channel, discord.TextChannel):
                try:
                    await channel.get_partial_message(msg_id).delete()
                except discord.HTTPException:
                    pass

    # ── Deleted channels ──

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Forget a deleted honeypot or log channel so it stops showing up in the settings."""
        if channel.guild.id not in self.configs:
            return
        try:
            cfg = await self.config(channel.guild.id)
        except Exception as exc:
            logger.warning("[ChoBait] Couldn't read settings after #%s was deleted: %s", channel, exc)
            return
        if prune_channel(cfg, channel.id):
            try:
                await self.store(channel.guild.id, cfg, keep_count=True)
                logger.info("[ChoBait] #%s was deleted; removed it from %s's settings", channel, channel.guild)
            except Exception as exc:
                logger.warning("[ChoBait] Couldn't save after #%s was deleted: %s", channel, exc)

    def prune_missing(self, guild: discord.Guild, cfg: dict[str, Any]) -> bool:
        """Drop channels deleted while the bot was offline. True if anything changed."""
        ids = [*cfg["channels"], *([cfg["log_channel"]] if cfg["log_channel"] else [])]
        changed = False
        for cid in ids:
            if guild.get_channel(cid) is None:
                changed = prune_channel(cfg, cid) or changed
        return changed

    # ── Slash commands ──

    @app_commands.command(name="chobait", description="Set up the ChoBait honeypot channel and its settings")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def chobait(self, interaction: discord.Interaction) -> None:
        cfg = await self.config(interaction.guild.id)
        if self.prune_missing(interaction.guild, cfg):   # deleted while the bot was offline
            asyncio.create_task(self.store(interaction.guild.id, cfg, keep_count=True))
        await interaction.response.send_modal(SetupModal(self, interaction.guild, cfg))

    @app_commands.command(name="chobait-messages", description="Customize the ChoBait warning, DM, and log messages")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def chobait_messages(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(MessagesModal(self, await self.config(interaction.guild.id)))

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            text = "🚫 You need **Manage Server** to configure ChoBait."
        else:
            logger.exception("[ChoBait] Command error: %s", error)
            text = "❌ Something went wrong. Check the bot log."
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(text, ephemeral=True)

    # ── The trap ──

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None or message.webhook_id or message.author.bot:
            return
        cached = self.configs.get(guild.id)   # cheap pre-check; the DB decides below
        if not cached or message.channel.id not in cached["channels"]:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        member = message.author if isinstance(message.author, discord.Member) else guild.get_member(message.author.id)
        if member is None:
            return
        try:
            cfg = await self.config(guild.id)
        except Exception as exc:
            logger.warning("[ChoBait] Couldn't read settings from the DB, using the last copy: %s", exc)
            cfg = cached
        if message.channel.id not in cfg["channels"]:   # removed from the DB since the last refresh
            return

        key = (guild.id, member.id)
        now = time.monotonic()
        self._recent = {k: t for k, t in self._recent.items() if now - t < DEDUPE_SECONDS}
        if key in self._recent:
            await self._delete(message)
            return
        self._recent[key] = now

        try:
            await self._trigger(message, member, cfg)
        except Exception:
            logger.exception("[ChoBait] Handling %s in %s failed", member, guild)

    async def _delete(self, message: discord.Message) -> None:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    async def _trigger(self, message: discord.Message, member: discord.Member, cfg: dict[str, Any]) -> None:
        guild = message.guild
        channel = message.channel
        action = cfg["action"]

        exempt = is_exempt(member, cfg)
        if exempt:
            await self._log(guild, cfg, member, channel, message,
                            note=f"⚠️ {member.mention} posted in the honeypot but wasn't actioned ({exempt}).")
            return

        me = guild.me
        if action != "disabled" and member.top_role >= me.top_role:
            await self._delete(message)
            await self._log(guild, cfg, member, channel, message,
                            note=f"⚠️ Couldn't act on {member.mention}: their top role is at or above mine. "
                                 "Move my role higher in Server Settings → Roles.")
            return

        # Count first so the DM/log show the new total.
        try:
            cfg = await self.bump_count(guild.id)
        except Exception as exc:
            logger.warning("[ChoBait] Couldn't save count: %s", exc)

        invite_url = ""
        if "reinvite" in cfg["options"] and action in ("softban", "kick"):
            try:
                invite = await channel.create_invite(max_age=86400 * 7, max_uses=1, unique=True,
                                                     reason=f"ChoBait reinvite for {member}")
                invite_url = invite.url
            except discord.HTTPException:
                pass

        values = placeholder_values(cfg, guild, member, channel, invite_url)

        # DM before acting: once they're out of the server the DM usually can't be delivered.
        if "no_dm" not in cfg["options"] and action != "disabled":
            text = render(message_text(cfg, "dm"), values)
            if invite_url and "{{reinvite:link}}" not in message_text(cfg, "dm"):
                text += f"\n\nIf this was a mistake, you can rejoin here: {invite_url}"
            try:
                await member.send(embed=discord.Embed(description=text, color=COLOR_WARN))
            except discord.HTTPException:
                pass

        reason = f"ChoBait: posted in honeypot #{channel}"
        error = ""
        try:
            if action == "softban":
                await guild.ban(member, reason=reason, delete_message_seconds=DELETE_SECONDS)
                await guild.unban(member, reason="ChoBait softban (ban + unban)")
            elif action == "ban":
                await guild.ban(member, reason=reason, delete_message_seconds=DELETE_SECONDS)
            elif action == "kick":
                await self._delete(message)
                await guild.kick(member, reason=reason)
            else:
                await self._delete(message)
        except discord.Forbidden:
            error = "I don't have permission to do that (check my role position and Ban/Kick Members)."
            await self._delete(message)
        except discord.HTTPException as exc:
            error = f"Discord returned an error: {exc.text or exc.status}"

        if not error:
            await self.update_counters(guild, cfg)
        logger.info("[ChoBait] %s %s (%s) in %s%s", action, member, member.id, guild,
                    f" — FAILED: {error}" if error else "")
        await self._log(guild, cfg, member, channel, message, values=values,
                        note=f"❌ Tried to {action} {member.mention} but failed: {error}" if error else None)

    async def _log(self, guild: discord.Guild, cfg: dict[str, Any], member: discord.Member,
                   channel, message: discord.Message, values: dict[str, str] | None = None,
                   note: str | None = None) -> None:
        log = guild.get_channel(cfg["log_channel"]) if cfg.get("log_channel") else None
        if not isinstance(log, (discord.TextChannel, discord.Thread)):
            return
        if note:
            embed = discord.Embed(description=note, color=COLOR_WARN)
        else:
            values = values or placeholder_values(cfg, guild, member, channel)
            embed = discord.Embed(description=render(message_text(cfg, "log"), values), color=COLOR_LOG)
        embed.set_author(name=f"{member} ({member.id})", icon_url=member.display_avatar.url)
        embed.set_footer(text="🪤 ChoBait")
        embed.timestamp = discord.utils.utcnow()
        if "forward" in cfg["options"] and can_read_content(self):
            content = message.content or "*(no text — attachment, sticker, or content not visible to the bot)*"
            embed.add_field(name="Message", value=content[:1000], inline=False)
            if message.attachments:
                embed.add_field(name="Attachments",
                                value="\n".join(a.filename for a in message.attachments)[:1000], inline=False)
        try:
            await log.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            logger.warning("[ChoBait] Couldn't post to log channel: %s", exc)
