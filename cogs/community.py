"""Community features: auto-moderation, mod log, welcome, levels, tickets, scheduled posts.

Who can do what:
- Settings that change the server (`/setup ...`, `/automod sync`, `/levels reward`,
  `/ticket panel`, `/schedule add|cancel`) are owner-only: the user ID in
  OWNER_USER_ID, never a role.
- `/warn` and `/cases` need Moderate Members (Discord checks the member's own permission).
- `/levels rank`, `/levels top` and the ticket buttons are for everyone.

While Vixen is offline:
- Native AutoMod rules (created by `/automod sync`) keep blocking spam and invites.
- Vixen's own rate and duplicate checks start empty after a restart.
- XP isn't earned, and nothing is caught up.
- Joins and leaves aren't logged.
- Scheduled posts follow `services/scheduling.decide`: run once if recently due,
  otherwise skip, and never flood.
- Ticket buttons answer "This interaction failed" until Vixen is back; the threads
  themselves stay.
"""

from __future__ import annotations

import asyncio
import io
import math
import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks
from sqlalchemy.exc import IntegrityError

from vixen.config import get_settings
from vixen.db import get_session
from vixen.logging import get_logger
from vixen.models.community import GuildConfig
from vixen.services import automod as am
from vixen.services import community as cm
from vixen.services import community_store as cs
from vixen.services import leveling as lv
from vixen.services.embeds import (
    EmbedDesignError,
    design_names,
    has_emoji,
    load_design,
    to_payload,
)
from vixen.services.scheduling import parse_every

log = get_logger(__name__)
NO_PINGS = discord.AllowedMentions.none()
TICKET_OPEN_ID = "vixen:ticket:open"
TICKET_CLOSE_ID = "vixen:ticket:close"
WARN_ESCALATE = 3  # warnings in 30 days that trigger a timeout
TICKET_COOLDOWN_S = 600.0  # one new ticket per member per 10 minutes
TICKET_MAX_OPEN = 25  # open tickets per server


def owner_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        owner = get_settings().owner_user_id
        if owner and interaction.user.id == owner:
            return True
        raise app_commands.CheckFailure("Only the server owner set in Vixen can do this.")

    return app_commands.check(predicate)


def guild_of(interaction: discord.Interaction) -> discord.Guild:
    """The interaction's server. Every command here is guild_only, so this never fails in use."""
    if interaction.guild is None:
        raise app_commands.NoPrivateMessage()
    return interaction.guild


def gid(interaction: discord.Interaction) -> int:
    return guild_of(interaction).id


def custom_id(interaction: discord.Interaction) -> str:
    data = cast(dict[str, Any], interaction.data or {})
    return str(data.get("custom_id", ""))


def embed(payload: dict) -> discord.Embed:
    return discord.Embed.from_dict(payload)


class Community(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.guard = am.MessageGuard()
        self.raid = am.RaidGuard()
        self._cfg_cache: dict[int, tuple[float, GuildConfig]] = {}
        # Things Vixen did itself, so the mod log doesn't report them twice.
        self._deleted_by_me: set[int] = set()
        self._roles_by_me: dict[tuple[int, int], float] = {}
        self._raid_joins: dict[int, int] = {}
        # XP cooldown in memory, so most messages never touch the database.
        self._xp_last: dict[tuple[int, int], float] = {}
        # Ticket abuse limits and double-click protection.
        self._ticket_last: dict[tuple[int, int], float] = {}
        self._locks: dict[object, asyncio.Lock] = {}
        self.scheduler.start()
        self.housekeeping.start()

    async def cog_unload(self) -> None:
        self.scheduler.cancel()
        self.housekeeping.cancel()

    # ------------------------------------------------------------------ helpers

    def lock(self, key) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def config(self, guild_id: int) -> GuildConfig:
        """Settings, cached for 30 seconds so busy channels don't hit the database per message."""
        hit = self._cfg_cache.get(guild_id)
        if hit and time.monotonic() - hit[0] < 30:
            return hit[1]
        async with self.lock(("config", guild_id)):
            async with get_session() as s:
                cfg = await cs.get_config(s, guild_id)
                s.expunge(cfg)
        self._cfg_cache[guild_id] = (time.monotonic(), cfg)
        return cfg

    def forget_config(self, guild_id: int) -> None:
        self._cfg_cache.pop(guild_id, None)

    async def modlog(self, guild: discord.Guild, payload: dict, file: discord.File | None = None):
        cfg = await self.config(guild.id)
        ch = guild.get_channel(cfg.modlog_channel_id) if cfg.modlog_channel_id else None
        if isinstance(ch, discord.TextChannel):
            try:
                if file is None:
                    await ch.send(embed=embed(payload), allowed_mentions=NO_PINGS)
                else:
                    await ch.send(embed=embed(payload), file=file, allowed_mentions=NO_PINGS)
            except discord.HTTPException:
                log.warning("modlog_send_failed", guild_id=guild.id)

    def loggable(self, channel) -> bool:
        """Only log message text from channels everyone can read: no private channels or tickets."""
        if isinstance(channel, discord.Thread):
            if channel.type is discord.ChannelType.private_thread:
                return False
            channel = channel.parent
        if channel is None or not hasattr(channel, "permissions_for"):
            return False
        return bool(channel.permissions_for(channel.guild.default_role).view_channel)

    def mark_role_change(self, member: discord.Member) -> None:
        self._roles_by_me[(member.guild.id, member.id)] = time.monotonic() + 10

    async def record_case(
        self, guild: discord.Guild, action: str, target: discord.abc.User, moderator, reason
    ):
        async with get_session() as s:
            case = await cs.add_case(s, guild.id, action, target.id, moderator.id, reason)
            no = case.case_no
        await self.modlog(
            guild,
            cm.case_embed(
                no, action, str(target), target.id, str(moderator), reason, datetime.now(UTC)
            ),
        )
        return no

    @tasks.loop(minutes=5)
    async def housekeeping(self):
        now = time.monotonic()
        self.guard.prune(now)
        self._xp_last = {k: t for k, t in self._xp_last.items() if now - t < lv.COOLDOWN_S}
        self._roles_by_me = {k: t for k, t in self._roles_by_me.items() if t > now}
        self._ticket_last = {
            k: t for k, t in self._ticket_last.items() if now - t < TICKET_COOLDOWN_S
        }
        if len(self._deleted_by_me) > 5000:
            self._deleted_by_me.clear()

    # ------------------------------------------------------------------ messages

    @commands.Cog.listener()
    async def on_message(self, m: discord.Message):
        if m.author.bot or m.guild is None or not isinstance(m.author, discord.Member):
            return
        guild, author = m.guild, m.author
        cfg = await self.config(guild.id)
        if cfg.automod_enabled and await self.automod(m, guild, author, cfg):
            return
        if cfg.levels_enabled:
            await self.give_xp(m, guild, author, cfg)

    async def automod(
        self, m: discord.Message, guild: discord.Guild, author: discord.Member, cfg: GuildConfig
    ) -> bool:
        """True if the message was removed."""
        channel = cast(discord.TextChannel, m.channel)
        perms = channel.permissions_for(author)
        exempt = perms.manage_messages or author.id == get_settings().owner_user_id
        self.guard.config = am.AutomodConfig(block_links=cfg.block_links)
        mentions = len(m.raw_mentions) + len(m.raw_role_mentions)
        v = self.guard.check(guild.id, author.id, m.content, time.monotonic(), mentions, exempt)
        if v.allowed:
            return False
        self._deleted_by_me.add(m.id)
        try:
            await m.delete()
        except discord.HTTPException:
            pass
        if v.reason.startswith("still cooling down"):
            return True  # the burst was already recorded as one case
        me = guild.me
        if v.action == "delete_timeout" and me.guild_permissions.moderate_members:
            try:
                until = timedelta(minutes=self.guard.config.timeout_minutes)
                await author.timeout(until, reason=f"Auto-moderation: {v.reason}")
            except discord.HTTPException:
                pass
        await self.record_case(guild, "automod", author, me, v.reason)
        return True

    async def remove_bad_edit(self, m: discord.Message) -> bool:
        """Apply the link rules to an edited message, so a harmless message
        can't be turned into an invite afterwards. True if it was removed."""
        guild, author = m.guild, m.author
        if guild is None or not isinstance(author, discord.Member):
            return False
        cfg = await self.config(guild.id)
        if not cfg.automod_enabled:
            return False
        channel = cast(discord.TextChannel, m.channel)
        if (
            channel.permissions_for(author).manage_messages
            or author.id == get_settings().owner_user_id
        ):
            return False
        reason = am.content_reason(m.content, am.AutomodConfig(block_links=cfg.block_links))
        if not reason:
            return False
        self._deleted_by_me.add(m.id)
        try:
            await m.delete()
        except discord.HTTPException:
            pass
        await self.record_case(guild, "automod", author, guild.me, f"{reason} (added by an edit)")
        return True

    async def give_xp(
        self, m: discord.Message, guild: discord.Guild, author: discord.Member, cfg: GuildConfig
    ) -> None:
        key, now = (guild.id, author.id), time.monotonic()
        if now - self._xp_last.get(key, -1e9) < lv.COOLDOWN_S:
            return  # inside the cooldown: no database work at all
        self._xp_last[key] = now
        try:
            async with get_session() as s:
                row, gained, before = await cs.add_message_xp(s, guild.id, author.id)
                level = row.level
                rewards = await cs.rewards(s, guild.id) if gained and level > before else {}
        except IntegrityError:
            return  # two first messages at once; the next one counts
        if not gained or level <= before:
            return
        await self.apply_rewards(author, level, rewards, cfg.stack_rewards)
        ch = guild.get_channel(cfg.levelup_channel_id) if cfg.levelup_channel_id else m.channel
        if isinstance(ch, discord.abc.Messageable):
            try:
                await ch.send(
                    f"{author.mention} reached level {level}.",
                    allowed_mentions=discord.AllowedMentions(users=[author]),
                )
            except discord.HTTPException:
                pass

    async def apply_rewards(self, member: discord.Member, level: int, rewards, stack: bool):
        add, remove = lv.reward_changes(level, rewards, [r.id for r in member.roles], stack)
        top = member.guild.me.top_role

        def safe(ids):
            # Only cosmetic roles below Vixen's own: a reward role that later gained
            # permissions is skipped rather than handed out for chatting.
            out = []
            for i in ids:
                r = member.guild.get_role(i)
                if r and r.permissions.value == 0 and r < top and not r.managed:
                    out.append(r)
            return out

        try:
            self.mark_role_change(member)
            if add and (roles := safe(add)):
                await member.add_roles(*roles, reason=f"Level {level}")
            if remove and (roles := safe(remove)):
                await member.remove_roles(*roles, reason=f"Level {level}")
        except discord.HTTPException:
            log.warning("level_reward_failed", guild_id=member.guild.id, user_id=member.id)

    # ------------------------------------------------------------------ mod log events

    @commands.Cog.listener()
    async def on_message_delete(self, m: discord.Message):
        if m.guild is None or m.author.bot:
            return
        if m.id in self._deleted_by_me:
            self._deleted_by_me.discard(m.id)
            return  # already logged as an auto-moderation case
        if not self.loggable(m.channel):
            return
        await self.modlog(
            m.guild,
            cm.log_embed(
                f"Message deleted in #{m.channel}",
                "bad",
                {"Author": f"{m.author} ({m.author.id})", "Content": m.content},
                datetime.now(UTC),
            ),
        )

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        if await self.remove_bad_edit(after):
            return
        if not self.loggable(after.channel):
            return
        await self.modlog(
            after.guild,
            cm.log_embed(
                f"Message edited in #{after.channel}",
                "warn",
                {
                    "Author": f"{after.author} ({after.author.id})",
                    "Before": before.content,
                    "After": after.content,
                    "Link": after.jump_url,
                },
                datetime.now(UTC),
            ),
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        g, now = member.guild, datetime.now(UTC)
        cfg = await self.config(g.id)
        mono = time.monotonic()
        if cfg.automod_enabled and self.raid.on_join(g.id, mono):
            self._raid_joins[g.id] = 0
            await self.modlog(
                g,
                cm.log_embed(
                    "Possible raid",
                    "bad",
                    {
                        "What": "Many joins in a short time. Welcomes and join logs pause "
                        "for a minute. Consider pausing invites."
                    },
                    now,
                ),
            )
        if self.raid.active(g.id, mono):
            self._raid_joins[g.id] = self._raid_joins.get(g.id, 0) + 1
            return  # during a raid: no welcome, no auto-role, no per-join log
        if self._raid_joins.get(g.id):
            count = self._raid_joins.pop(g.id)
            await self.modlog(
                g,
                cm.log_embed(
                    "Raid window ended",
                    "warn",
                    {"Joins while paused": str(count)},
                    now,
                ),
            )
        age = (now - member.created_at).total_seconds() / 86400
        lines = {"Member": f"{member} ({member.id})", "Account age": f"{age:.1f} days"}
        if am.account_too_new(age, am.AutomodConfig()):
            lines["Note"] = "New account"
        await self.modlog(g, cm.log_embed("Member joined", "ok", lines, now))
        if cfg.autorole_id:
            role = g.get_role(cfg.autorole_id)
            if role and role < g.me.top_role:
                try:
                    self.mark_role_change(member)
                    await member.add_roles(role, reason="Auto-role on join")
                except discord.HTTPException:
                    log.warning("autorole_failed", guild_id=g.id)
        if cfg.welcome_channel_id:
            ch = g.get_channel(cfg.welcome_channel_id)
            if isinstance(ch, discord.TextChannel):
                payload = cm.welcome_embed(
                    cfg.welcome_text or cm.WELCOME_DEFAULT,
                    member.display_name,
                    member.mention,
                    g.name,
                    g.member_count or 0,
                )
                try:
                    await ch.send(
                        embed=embed(payload),
                        allowed_mentions=discord.AllowedMentions(users=[member]),
                    )
                except discord.HTTPException:
                    log.warning("welcome_failed", guild_id=g.id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if self.raid.active(member.guild.id, time.monotonic()):
            return
        await self.modlog(
            member.guild,
            cm.log_embed(
                "Member left", "muted", {"Member": f"{member} ({member.id})"}, datetime.now(UTC)
            ),
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        added = [r.name for r in after.roles if r not in before.roles]
        removed = [r.name for r in before.roles if r not in after.roles]
        if not (added or removed):
            return
        if self._roles_by_me.get((after.guild.id, after.id), 0) > time.monotonic():
            return  # Vixen's own change (auto-role, level reward)
        await self.modlog(
            after.guild,
            cm.log_embed(
                "Roles changed",
                "info",
                {
                    "Member": f"{after} ({after.id})",
                    "Added": ", ".join(added) or "none",
                    "Removed": ", ".join(removed) or "none",
                },
                datetime.now(UTC),
            ),
        )

    # ------------------------------------------------------------------ /setup (owner)

    setup_group = app_commands.Group(
        name="setup",
        description="Server settings (owner only)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    async def _save(self, interaction: discord.Interaction, text: str, **values):
        async with get_session() as s:
            await cs.set_config(s, gid(interaction), **values)
        self.forget_config(gid(interaction))
        await interaction.response.send_message(text, ephemeral=True)

    @setup_group.command(name="modlog", description="Channel for the moderation log")
    @owner_only()
    async def setup_modlog(self, interaction: discord.Interaction, channel: discord.TextChannel):
        await self._save(interaction, f"Mod log: {channel.mention}.", modlog_channel_id=channel.id)

    @setup_group.command(name="welcome", description="Welcome channel, text and join role")
    @app_commands.describe(
        text="Placeholders: {user} {mention} {server} {count}. Leave empty for the default.",
        role="Role given to everyone who joins",
        clear_role="Stop giving a role on join",
    )
    @owner_only()
    async def setup_welcome(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        text: str | None = None,
        role: discord.Role | None = None,
        clear_role: bool = False,
    ):
        if text:
            try:
                cm.validate_template(text)
            except ValueError as e:
                await interaction.response.send_message(str(e), ephemeral=True)
                return
        values = {"welcome_channel_id": channel.id, "welcome_text": text}
        if role or clear_role:
            if role and (
                role.managed or role.permissions.value or role >= guild_of(interaction).me.top_role
            ):
                await interaction.response.send_message(
                    "The join role must be a plain role with no permissions, below Vixen's role.",
                    ephemeral=True,
                )
                return
            values["autorole_id"] = role.id if role else None
        await self._save(interaction, f"Welcome messages go to {channel.mention}.", **values)

    @setup_group.command(name="automod", description="Turn Vixen's spam and link checks on or off")
    @owner_only()
    async def setup_automod(
        self, interaction: discord.Interaction, enabled: bool, block_links: bool = False
    ):
        await self._save(
            interaction,
            f"Auto-moderation {'on' if enabled else 'off'}"
            + (", links limited to the allowed list." if block_links else "."),
            automod_enabled=enabled,
            block_links=block_links,
        )

    @setup_group.command(name="levels", description="Turn levels on or off")
    @owner_only()
    async def setup_levels(
        self,
        interaction: discord.Interaction,
        enabled: bool,
        announce_in: discord.TextChannel | None = None,
        stack_rewards: bool = True,
    ):
        await self._save(
            interaction,
            f"Levels {'on' if enabled else 'off'}.",
            levels_enabled=enabled,
            levelup_channel_id=announce_in.id if announce_in else None,
            stack_rewards=stack_rewards,
        )

    @setup_group.command(name="tickets", description="Where tickets open, and who handles them")
    @owner_only()
    async def setup_tickets(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        staff_role: discord.Role,
    ):
        await self._save(
            interaction,
            f"Tickets open as private threads in {channel.mention}; {staff_role.name} is added.",
            ticket_channel_id=channel.id,
            ticket_staff_role_id=staff_role.id,
        )

    @setup_group.command(name="show", description="Show the current settings")
    @owner_only()
    async def setup_show(self, interaction: discord.Interaction):
        cfg = await self.config(gid(interaction))
        lines = {k: str(getattr(cfg, k)) for k in sorted(cs.CONFIG_FIELDS)}
        await interaction.response.send_message(
            embed=embed(cm.log_embed("Vixen settings", "info", lines, datetime.now(UTC))),
            ephemeral=True,
        )

    # ------------------------------------------------------------------ automod sync (owner)

    automod_group = app_commands.Group(
        name="automod",
        description="Discord's own AutoMod rules",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @automod_group.command(
        name="sync",
        description="Create Vixen's native AutoMod rules (they work while Vixen is off)",
    )
    @owner_only()
    async def automod_sync(self, interaction: discord.Interaction):
        g = guild_of(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        cfg = await self.config(g.id)
        staff = [r.id for r in g.roles if r.permissions.manage_messages and not r.managed]
        existing = {r.name for r in await g.fetch_automod_rules()}
        made, failed = [], []
        for rule in am.native_rules(am.AutomodConfig(), staff, cfg.modlog_channel_id):
            if rule["name"] in existing:
                continue
            try:
                await self.bot.http.request(
                    discord.http.Route(
                        "POST", "/guilds/{guild_id}/auto-moderation/rules", guild_id=g.id
                    ),
                    json=rule,
                    reason="Vixen AutoMod sync",
                )
                made.append(rule["name"])
            except discord.HTTPException as e:
                failed.append(f"{rule['name']}: {e.text or e.status}")
        text = f"Created: {', '.join(made) or 'none (already there)'}."
        if failed:
            text += "\nFailed: " + "; ".join(failed)
        await interaction.followup.send(text, ephemeral=True)

    # ------------------------------------------------------------------ cases (moderators)

    @app_commands.command(name="warn", description="Warn a member and record a case")
    @app_commands.guild_only()
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warn(self, interaction: discord.Interaction, member: discord.Member, reason: str):
        g, actor = guild_of(interaction), interaction.user
        problem = None
        if member.bot:
            problem = "Bots can't be warned."
        elif member.id == actor.id:
            problem = "You can't warn yourself."
        elif member.id in (g.owner_id, get_settings().owner_user_id):
            problem = "The owner can't be warned."
        elif (
            isinstance(actor, discord.Member)
            and actor.id != g.owner_id
            and member.top_role >= actor.top_role
        ):
            problem = "You can only warn members below your top role."
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        no = await self.record_case(g, "warn", member, interaction.user, reason)
        since = datetime.now(UTC) - timedelta(days=30)
        async with get_session() as s:
            recent = await cs.count_recent(s, g.id, member.id, "warn", since)
        note = ""
        if recent >= WARN_ESCALATE and g.me.guild_permissions.moderate_members:
            try:
                await member.timeout(timedelta(hours=1), reason=f"{recent} warnings in 30 days")
                await self.record_case(g, "timeout", member, g.me, f"{recent} warnings in 30 days")
                note = f" That is {recent} warnings in 30 days, so they are timed out for 1 hour."
            except discord.HTTPException:
                note = " Escalation to a timeout failed: check Vixen's role position."
        try:
            await member.send(f"You were warned in {g.name}: {reason}")
        except discord.HTTPException:
            pass
        await interaction.followup.send(
            f"Case {no}: warned {member.mention}.{note}", ephemeral=True, allowed_mentions=NO_PINGS
        )

    @app_commands.command(name="cases", description="A member's moderation history")
    @app_commands.guild_only()
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    async def cases(self, interaction: discord.Interaction, member: discord.User):
        async with get_session() as s:
            rows = await cs.cases_for(s, gid(interaction), member.id)
        if not rows:
            await interaction.response.send_message(f"No cases for {member}.", ephemeral=True)
            return
        lines = {
            f"Case {c.case_no}: {c.action}": f"{(c.reason or 'No reason')[:200]} "
            f"({c.created_at:%Y-%m-%d})"
            for c in rows
        }
        await interaction.response.send_message(
            embed=embed(cm.log_embed(f"Cases for {member}", "warn", lines, datetime.now(UTC))),
            ephemeral=True,
        )

    # ------------------------------------------------------------------ levels

    levels_group = app_commands.Group(name="levels", description="Levels", guild_only=True)

    @levels_group.command(name="rank", description="Your level, or someone else's")
    async def rank(self, interaction: discord.Interaction, member: discord.Member | None = None):
        target: discord.Member | discord.User = member or interaction.user
        async with get_session() as s:
            row = await cs.get_xp(s, gid(interaction), target.id)
            xp = row.xp if row else 0
            place = await cs.rank_of(s, gid(interaction), xp)
        level, into, need = lv.progress(xp)
        e = discord.Embed(title=f"{target.display_name}", colour=cm.COLOURS["info"])
        e.add_field(name="Level", value=str(level))
        e.add_field(name="Rank", value=f"#{place}")
        e.add_field(name="XP", value=str(xp))
        e.add_field(name="Next level", value=f"{lv.bar(into, need)} {into}/{need}", inline=False)
        await interaction.response.send_message(embed=e)

    @levels_group.command(name="top", description="The most active members")
    async def levels_top(self, interaction: discord.Interaction):
        async with get_session() as s:
            rows = await cs.top_xp(s, gid(interaction))
        if not rows:
            await interaction.response.send_message("Nobody has XP yet.", ephemeral=True)
            return
        lines = [f"{i}. <@{r.user_id}>  level {r.level}, {r.xp} XP" for i, r in enumerate(rows, 1)]
        e = discord.Embed(title="Top members", description="\n".join(lines), colour=0x58A6FF)
        await interaction.response.send_message(embed=e, allowed_mentions=NO_PINGS)

    @levels_group.command(
        name="reward", description="Give a role at a level (empty role removes it)"
    )
    @owner_only()
    async def levels_reward(
        self, interaction: discord.Interaction, level: int, role: discord.Role | None = None
    ):
        if role and (role.managed or role.permissions.value):
            await interaction.response.send_message(
                "Reward roles must be plain roles with no permissions.", ephemeral=True
            )
            return
        try:
            async with get_session() as s:
                await cs.set_reward(s, gid(interaction), level, role.id if role else None)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        text = f"Level {level} now gives {role.name}." if role else f"Level {level} reward removed."
        await interaction.response.send_message(text, ephemeral=True)

    # ------------------------------------------------------------------ tickets

    ticket_group = app_commands.Group(name="ticket", description="Support tickets", guild_only=True)

    @ticket_group.command(name="panel", description="Post the 'Open a ticket' panel here")
    @owner_only()
    async def ticket_panel(self, interaction: discord.Interaction):
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Open a ticket", style=discord.ButtonStyle.primary, custom_id=TICKET_OPEN_ID
            )
        )
        e = discord.Embed(
            title="Support tickets",
            description="Need help from the staff, privately? Press the button. "
            "Vixen opens a private thread that only you and the staff can see.",
            colour=cm.COLOURS["info"],
        )
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("Run this in a text channel.", ephemeral=True)
            return
        await interaction.channel.send(embed=e, view=view)
        await interaction.response.send_message("Panel posted.", ephemeral=True)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type is not discord.InteractionType.component or interaction.guild is None:
            return
        cid = custom_id(interaction)
        if cid == TICKET_OPEN_ID:
            await self.open_ticket(interaction)
        elif cid == TICKET_CLOSE_ID:
            await self.close_ticket(interaction)

    async def open_ticket(self, interaction: discord.Interaction):
        g, user = guild_of(interaction), interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)
        # One handler at a time per member: a double click can't open two tickets.
        async with self.lock(("ticket-open", g.id, user.id)):
            try:
                text = await self._open_ticket(g, user)
            except Exception:
                log.exception("ticket_open_failed", guild_id=g.id)
                text = "Something went wrong opening your ticket. Ask a moderator."
        await interaction.followup.send(text, ephemeral=True)

    async def _open_ticket(self, g: discord.Guild, user) -> str:
        cfg = await self.config(g.id)
        parent = g.get_channel(cfg.ticket_channel_id) if cfg.ticket_channel_id else None
        if not isinstance(parent, discord.TextChannel):
            return "Tickets aren't set up yet."
        mine = parent.permissions_for(g.me)
        if not (mine.create_private_threads and mine.send_messages_in_threads):
            return "I need Create Private Threads and Send Messages in Threads in that channel."
        key, now = (g.id, user.id), time.monotonic()
        async with get_session() as s:
            if await cs.open_tickets_for(s, g.id, user.id):
                return "You already have an open ticket."
            wait = TICKET_COOLDOWN_S - (now - self._ticket_last.get(key, -1e9))
            if wait > 0:
                return f"You can open another ticket in {math.ceil(wait / 60)} minute(s)."
            if await cs.count_open_tickets(s, g.id) >= TICKET_MAX_OPEN:
                return "The staff have too many open tickets right now. Try again later."
            ticket = await cs.open_ticket(s, g.id, user.id, None)
            number = ticket.number
            # A failure here raises out of the session, which rolls the ticket row back.
            thread = await parent.create_thread(
                name=cm.ticket_name(number, user.name),
                type=discord.ChannelType.private_thread,
                invitable=False,
                reason=f"Ticket {number}",
            )
            ticket.thread_id = thread.id
        self._ticket_last[key] = now
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Close ticket", style=discord.ButtonStyle.danger, custom_id=TICKET_CLOSE_ID
            )
        )
        # Add people explicitly: a role mention only adds members if the role is mentionable.
        await thread.add_user(user)
        staff = g.get_role(cfg.ticket_staff_role_id) if cfg.ticket_staff_role_id else None
        if staff:
            for m in staff.members[:20]:
                if not m.bot:
                    try:
                        await thread.add_user(m)
                    except discord.HTTPException:
                        pass
        await thread.send(
            f"{user.mention}\nTicket {number}. Describe what you need; staff will reply here.",
            view=view,
            allowed_mentions=discord.AllowedMentions(users=[user]),
        )
        return f"Your ticket is open: {thread.mention}"

    async def close_ticket(self, interaction: discord.Interaction):
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            return
        async with self.lock(("ticket-close", thread.id)):
            await self._close_ticket(interaction, thread)

    async def _close_ticket(self, interaction: discord.Interaction, thread: discord.Thread):
        async with get_session() as s:
            ticket = await cs.ticket_by_thread(s, thread.id)
            if ticket is None or not ticket.open:
                await interaction.response.send_message("This ticket is closed.", ephemeral=True)
                return
            cfg = await self.config(gid(interaction))
            staff = guild_of(interaction).get_role(cfg.ticket_staff_role_id or 0)
            member = interaction.user
            allowed = member.id == ticket.opener_id or (
                isinstance(member, discord.Member)
                and (member.guild_permissions.manage_messages or (staff and staff in member.roles))
            )
            if not allowed:
                await interaction.response.send_message(
                    "Only the person who opened it, or staff, can close it.", ephemeral=True
                )
                return
            await cs.close_ticket(s, ticket, member.id)
            number = ticket.number
        await interaction.response.send_message(
            f"Ticket closed by {member.mention}.", allowed_mentions=NO_PINGS
        )
        lines = [
            (msg.created_at, str(msg.author), msg.content)
            async for msg in thread.history(limit=500, oldest_first=True)
            if msg.content
        ]
        data = io.BytesIO(cm.transcript(lines).encode("utf-8"))
        await self.modlog(
            guild_of(interaction),
            cm.log_embed(
                f"Ticket {number} closed",
                "muted",
                {"Thread": thread.mention, "Closed by": str(member)},
                datetime.now(UTC),
            ),
            file=discord.File(data, filename=f"ticket-{number:04d}.txt"),
        )
        # Locking needs Manage Threads. Without it the thread is only archived, and a
        # new message reopens the thread but not the ticket (it stays closed in Vixen).
        can_lock = thread.permissions_for(guild_of(interaction).me).manage_threads
        try:
            await thread.edit(archived=True, locked=can_lock)
        except discord.HTTPException:
            log.warning("ticket_archive_failed", thread_id=thread.id)

    # ------------------------------------------------------------------ scheduled posts

    schedule_group = app_commands.Group(
        name="schedule",
        description="Scheduled posts (owner only)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @schedule_group.command(name="add", description="Post text or an embed design later")
    @app_commands.describe(
        in_minutes="Minutes from now",
        every="Repeat: 30m, 2h, 1d, 1w, or leave empty for once",
        text="Message text (or use design)",
        design="Name of an embed design in data/embeds",
    )
    @owner_only()
    async def schedule_add(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        in_minutes: app_commands.Range[int, 1, 525600],
        every: str = "",
        text: str | None = None,
        design: str | None = None,
    ):
        try:
            repeat = parse_every(every)
            if text and has_emoji(text):
                raise ValueError("no emoji in scheduled posts")
            if design and design not in design_names(cs_design_dir()):
                raise ValueError(f"no design named {design!r}")
            async with get_session() as s:
                post = await cs.schedule_post(
                    s,
                    gid(interaction),
                    channel.id,
                    interaction.user.id,
                    datetime.now(UTC) + timedelta(minutes=in_minutes),
                    content=text,
                    design=design,
                    repeat=repeat,
                )
                pid, due = post.id, post.due_at
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Scheduled post {pid} for <t:{int(due.timestamp())}:f> in {channel.mention}"
            + (f", repeating every {every}." if repeat else "."),
            ephemeral=True,
        )

    @schedule_group.command(name="list", description="Upcoming scheduled posts")
    @owner_only()
    async def schedule_list(self, interaction: discord.Interaction):
        async with get_session() as s:
            posts = await cs.posts_for_guild(s, gid(interaction))
        if not posts:
            await interaction.response.send_message("Nothing scheduled.", ephemeral=True)
            return
        lines = [
            f"{p.id}. <#{p.channel_id}> at <t:{int(cs.as_utc(p.due_at).timestamp())}:f>"
            + (f", every {p.repeat_minutes} min" if p.repeat_minutes else "")
            + f": {p.design or (p.content or '')[:60]}"
            for p in posts
        ]
        await interaction.response.send_message("\n".join(lines)[:1990], ephemeral=True)

    @schedule_group.command(name="cancel", description="Cancel a scheduled post")
    @owner_only()
    async def schedule_cancel(self, interaction: discord.Interaction, post_id: int):
        async with get_session() as s:
            ok = await cs.cancel_post(s, gid(interaction), post_id)
        await interaction.response.send_message(
            f"Post {post_id} cancelled." if ok else f"No active post {post_id} here.",
            ephemeral=True,
        )

    @tasks.loop(seconds=30)
    async def scheduler(self):
        try:
            async with get_session() as s:
                due = await cs.due_posts(s)
                jobs = [
                    (p.id, p.guild_id, p.channel_id, p.content, p.design, run, late)
                    for p, run, late in due
                ]
        except Exception:
            log.exception("scheduler_query_failed")
            return
        for pid, gid, cid, content, design, run, late in jobs:
            if not run:
                log.info("scheduled_post_skipped", post_id=pid, guild_id=gid)
                continue
            ch = self.bot.get_channel(cid)
            if not isinstance(ch, discord.TextChannel):
                continue
            try:
                if design:
                    payload = to_payload(load_design(cs_design_dir() / f"{design}.json"))
                    await ch.send(embed=embed(payload), allowed_mentions=NO_PINGS)
                else:
                    await ch.send(content[:2000], allowed_mentions=NO_PINGS)
                log.info("scheduled_post_sent", post_id=pid, late=late)
            except (discord.HTTPException, EmbedDesignError):
                log.exception("scheduled_post_failed", post_id=pid)

    @scheduler.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ errors

    async def cog_app_command_error(self, interaction: discord.Interaction, error):
        if isinstance(error, app_commands.MissingPermissions):
            text = "You need " + ", ".join(error.missing_permissions) + " for that."
        elif isinstance(error, app_commands.CheckFailure):
            text = str(error) or "You can't use that here."
        else:
            log.exception("community_command_failed", error=repr(error))
            text = f"That failed: {type(error).__name__}."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)


def cs_design_dir():
    from pathlib import Path

    return Path(__file__).resolve().parents[1] / "data" / "embeds"


async def setup(bot: commands.Bot):
    await bot.add_cog(Community(bot))
