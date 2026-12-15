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

import io
import time
from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vixen.config import get_settings
from vixen.db import get_session
from vixen.logging import get_logger
from vixen.services import automod as am
from vixen.services import community as cm
from vixen.services import community_store as cs
from vixen.services import leveling as lv
from vixen.services.embeds import EmbedDesignError, design_names, load_design, to_payload
from vixen.services.scheduling import parse_every

log = get_logger(__name__)
NO_PINGS = discord.AllowedMentions.none()
TICKET_OPEN_ID = "vixen:ticket:open"
TICKET_CLOSE_ID = "vixen:ticket:close"
WARN_ESCALATE = 3  # warnings in 30 days that trigger a timeout


def owner_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        owner = get_settings().owner_user_id
        if owner and interaction.user.id == owner:
            return True
        raise app_commands.CheckFailure("Only the server owner set in Vixen can do this.")

    return app_commands.check(predicate)


def embed(payload: dict) -> discord.Embed:
    return discord.Embed.from_dict(payload)


class Community(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.guard = am.MessageGuard()
        self.raid = am.RaidGuard()
        self._cfg_cache: dict[int, tuple[float, object]] = {}
        self.scheduler.start()

    def cog_unload(self) -> None:
        self.scheduler.cancel()

    # ------------------------------------------------------------------ helpers

    async def config(self, guild_id: int):
        """Settings, cached for 30 seconds so busy channels don't hit the database per message."""
        hit = self._cfg_cache.get(guild_id)
        if hit and time.monotonic() - hit[0] < 30:
            return hit[1]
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
                await ch.send(embed=embed(payload), file=file, allowed_mentions=NO_PINGS)
            except discord.HTTPException:
                log.warning("modlog_send_failed", guild_id=guild.id)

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

    # ------------------------------------------------------------------ messages

    @commands.Cog.listener()
    async def on_message(self, m: discord.Message):
        if m.author.bot or m.guild is None or not isinstance(m.author, discord.Member):
            return
        cfg = await self.config(m.guild.id)
        if cfg.automod_enabled and await self.automod(m, cfg):
            return
        if cfg.levels_enabled:
            await self.give_xp(m, cfg)

    async def automod(self, m: discord.Message, cfg) -> bool:
        """True if the message was removed."""
        perms = m.channel.permissions_for(m.author)
        exempt = perms.manage_messages or m.author.id == get_settings().owner_user_id
        self.guard.config = am.AutomodConfig(block_links=cfg.block_links)
        mentions = len(m.raw_mentions) + len(m.raw_role_mentions)
        v = self.guard.check(m.guild.id, m.author.id, m.content, time.monotonic(), mentions, exempt)
        if v.allowed:
            return False
        try:
            await m.delete()
        except discord.HTTPException:
            pass
        me = m.guild.me
        if v.action == "delete_timeout" and me.guild_permissions.moderate_members:
            try:
                until = timedelta(minutes=self.guard.config.timeout_minutes)
                await m.author.timeout(until, reason=f"Auto-moderation: {v.reason}")
            except discord.HTTPException:
                pass
        await self.record_case(m.guild, "automod", m.author, me, v.reason)
        return True

    async def give_xp(self, m: discord.Message, cfg) -> None:
        async with get_session() as s:
            row, gained, before = await cs.add_message_xp(s, m.guild.id, m.author.id)
            level = row.level
            rewards = await cs.rewards(s, m.guild.id) if gained and level > before else {}
        if not gained or level <= before:
            return
        await self.apply_rewards(m.author, level, rewards, cfg.stack_rewards)
        ch = m.guild.get_channel(cfg.levelup_channel_id) if cfg.levelup_channel_id else m.channel
        if isinstance(ch, discord.abc.Messageable):
            try:
                await ch.send(
                    f"{m.author.mention} reached level {level}.",
                    allowed_mentions=discord.AllowedMentions(users=[m.author]),
                )
            except discord.HTTPException:
                pass

    async def apply_rewards(self, member: discord.Member, level: int, rewards, stack: bool):
        add, remove = lv.reward_changes(level, rewards, [r.id for r in member.roles], stack)
        roles = {r.id: r for r in member.guild.roles}
        try:
            if add:
                await member.add_roles(
                    *(roles[i] for i in add if i in roles), reason=f"Level {level}"
                )
            if remove:
                await member.remove_roles(
                    *(roles[i] for i in remove if i in roles), reason=f"Level {level}"
                )
        except discord.HTTPException:
            log.warning("level_reward_failed", guild_id=member.guild.id, user_id=member.id)

    # ------------------------------------------------------------------ mod log events

    @commands.Cog.listener()
    async def on_message_delete(self, m: discord.Message):
        if m.guild is None or m.author.bot:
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
        age = (now - member.created_at).total_seconds() / 86400
        lines = {"Member": f"{member} ({member.id})", "Account age": f"{age:.1f} days"}
        if am.account_too_new(age, am.AutomodConfig()):
            lines["Note"] = "New account"
        await self.modlog(g, cm.log_embed("Member joined", "ok", lines, now))
        if cfg.automod_enabled and self.raid.on_join(g.id, time.monotonic()):
            await self.modlog(
                g,
                cm.log_embed(
                    "Possible raid",
                    "bad",
                    {"What": "Many joins in a short time. Consider pausing invites."},
                    now,
                ),
            )
        if cfg.autorole_id:
            role = g.get_role(cfg.autorole_id)
            if role:
                try:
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
        name="setup", description="Server settings (owner only)", guild_only=True
    )

    async def _save(self, interaction: discord.Interaction, text: str, **values):
        async with get_session() as s:
            await cs.set_config(s, interaction.guild_id, **values)
        self.forget_config(interaction.guild_id)
        await interaction.response.send_message(text, ephemeral=True)

    @setup_group.command(name="modlog", description="Channel for the moderation log")
    @owner_only()
    async def setup_modlog(self, interaction: discord.Interaction, channel: discord.TextChannel):
        await self._save(interaction, f"Mod log: {channel.mention}.", modlog_channel_id=channel.id)

    @setup_group.command(name="welcome", description="Welcome channel, text and join role")
    @app_commands.describe(
        text="Placeholders: {user} {mention} {server} {count}. Leave empty for the default.",
        role="Role given to everyone who joins",
    )
    @owner_only()
    async def setup_welcome(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        text: str | None = None,
        role: discord.Role | None = None,
    ):
        if text:
            try:
                cm.validate_template(text)
            except ValueError as e:
                await interaction.response.send_message(str(e), ephemeral=True)
                return
        await self._save(
            interaction,
            f"Welcome messages go to {channel.mention}.",
            welcome_channel_id=channel.id,
            welcome_text=text,
            autorole_id=role.id if role else None,
        )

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
        cfg = await self.config(interaction.guild_id)
        lines = {k: str(getattr(cfg, k)) for k in sorted(cs.CONFIG_FIELDS)}
        await interaction.response.send_message(
            embed=embed(cm.log_embed("Vixen settings", "info", lines, datetime.now(UTC))),
            ephemeral=True,
        )

    # ------------------------------------------------------------------ automod sync (owner)

    automod_group = app_commands.Group(
        name="automod", description="Discord's own AutoMod rules", guild_only=True
    )

    @automod_group.command(
        name="sync",
        description="Create Vixen's native AutoMod rules (they work while Vixen is off)",
    )
    @owner_only()
    async def automod_sync(self, interaction: discord.Interaction):
        g = interaction.guild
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
        g = interaction.guild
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
        await interaction.response.send_message(
            f"Case {no}: warned {member.mention}.{note}", ephemeral=True, allowed_mentions=NO_PINGS
        )

    @app_commands.command(name="cases", description="A member's moderation history")
    @app_commands.guild_only()
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    async def cases(self, interaction: discord.Interaction, member: discord.User):
        async with get_session() as s:
            rows = await cs.cases_for(s, interaction.guild_id, member.id)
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
        member = member or interaction.user
        async with get_session() as s:
            row = await cs.get_xp(s, interaction.guild_id, member.id)
            xp = row.xp if row else 0
            place = await cs.rank_of(s, interaction.guild_id, xp)
        level, into, need = lv.progress(xp)
        e = discord.Embed(title=f"{member.display_name}", colour=cm.COLOURS["info"])
        e.add_field(name="Level", value=str(level))
        e.add_field(name="Rank", value=f"#{place}")
        e.add_field(name="XP", value=str(xp))
        e.add_field(name="Next level", value=f"{lv.bar(into, need)} {into}/{need}", inline=False)
        await interaction.response.send_message(embed=e)

    @levels_group.command(name="top", description="The most active members")
    async def levels_top(self, interaction: discord.Interaction):
        async with get_session() as s:
            rows = await cs.top_xp(s, interaction.guild_id)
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
                await cs.set_reward(s, interaction.guild_id, level, role.id if role else None)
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
        await interaction.channel.send(embed=e, view=view)
        await interaction.response.send_message("Panel posted.", ephemeral=True)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type is not discord.InteractionType.component or interaction.guild is None:
            return
        cid = (interaction.data or {}).get("custom_id")
        if cid == TICKET_OPEN_ID:
            await self.open_ticket(interaction)
        elif cid == TICKET_CLOSE_ID:
            await self.close_ticket(interaction)

    async def open_ticket(self, interaction: discord.Interaction):
        g, user = interaction.guild, interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)
        cfg = await self.config(g.id)
        parent = g.get_channel(cfg.ticket_channel_id) if cfg.ticket_channel_id else None
        if not isinstance(parent, discord.TextChannel):
            await interaction.followup.send("Tickets aren't set up yet.", ephemeral=True)
            return
        async with get_session() as s:
            if await cs.open_tickets_for(s, g.id, user.id):
                await interaction.followup.send("You already have an open ticket.", ephemeral=True)
                return
            ticket = await cs.open_ticket(s, g.id, user.id, None)
            number = ticket.number
            try:
                thread = await parent.create_thread(
                    name=cm.ticket_name(number, user.name),
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    reason=f"Ticket {number}",
                )
            except discord.HTTPException:
                await interaction.followup.send(
                    "I couldn't open a private thread there. Check my permissions.",
                    ephemeral=True,
                )
                raise  # rolls back the ticket row
            ticket.thread_id = thread.id
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Close ticket", style=discord.ButtonStyle.danger, custom_id=TICKET_CLOSE_ID
            )
        )
        staff = g.get_role(cfg.ticket_staff_role_id) if cfg.ticket_staff_role_id else None
        pings = [user.mention] + ([staff.mention] if staff else [])
        await thread.send(
            f"{' '.join(pings)}\nTicket {number}. Describe what you need; staff will reply here.",
            view=view,
            allowed_mentions=discord.AllowedMentions(users=[user], roles=[staff] if staff else []),
        )
        await interaction.followup.send(f"Your ticket is open: {thread.mention}", ephemeral=True)

    async def close_ticket(self, interaction: discord.Interaction):
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            return
        async with get_session() as s:
            ticket = await cs.ticket_by_thread(s, thread.id)
            if ticket is None or not ticket.open:
                await interaction.response.send_message("This ticket is closed.", ephemeral=True)
                return
            cfg = await self.config(interaction.guild_id)
            staff = interaction.guild.get_role(cfg.ticket_staff_role_id or 0)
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
        await interaction.response.send_message(f"Ticket closed by {member.mention}.")
        lines = [
            (msg.created_at, str(msg.author), msg.content)
            async for msg in thread.history(limit=500, oldest_first=True)
            if msg.content
        ]
        data = io.BytesIO(cm.transcript(lines).encode("utf-8"))
        await self.modlog(
            interaction.guild,
            cm.log_embed(
                f"Ticket {number} closed",
                "muted",
                {"Thread": thread.mention, "Closed by": str(member)},
                datetime.now(UTC),
            ),
            file=discord.File(data, filename=f"ticket-{number:04d}.txt"),
        )
        try:
            await thread.edit(archived=True, locked=True)
        except discord.HTTPException:
            await thread.edit(archived=True)

    # ------------------------------------------------------------------ scheduled posts

    schedule_group = app_commands.Group(
        name="schedule", description="Scheduled posts (owner only)", guild_only=True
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
            if design and design not in design_names(cs_design_dir()):
                raise ValueError(f"no design named {design!r}")
            async with get_session() as s:
                post = await cs.schedule_post(
                    s,
                    interaction.guild_id,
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
            posts = await cs.posts_for_guild(s, interaction.guild_id)
        if not posts:
            await interaction.response.send_message("Nothing scheduled.", ephemeral=True)
            return
        lines = [
            f"{p.id}. <#{p.channel_id}> at <t:{int(cs._aware(p.due_at).timestamp())}:f>"
            + (f", every {p.repeat_minutes} min" if p.repeat_minutes else "")
            + f": {p.design or (p.content or '')[:60]}"
            for p in posts
        ]
        await interaction.response.send_message("\n".join(lines)[:1990], ephemeral=True)

    @schedule_group.command(name="cancel", description="Cancel a scheduled post")
    @owner_only()
    async def schedule_cancel(self, interaction: discord.Interaction, post_id: int):
        async with get_session() as s:
            ok = await cs.cancel_post(s, interaction.guild_id, post_id)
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
