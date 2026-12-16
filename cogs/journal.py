"""The journal: Vixen's memory of what happens in the servers it watches.

Architect phase 1, read-only. Nothing here changes a server.

- Records messages, edits, deletes, member joins and leaves, and channel and
  role changes, for the servers in JOURNAL_GUILDS only (by default the
  Claude-managed ones). Other servers are never recorded.
- Takes a layout snapshot (roles, channels, permissions) once a day and after
  every channel or role change, storing it only when something differs.
- Drops message text after JOURNAL_KEEP_DAYS; counts and events stay.
- `!changes [days]` (owner only, DM or a watched server): what changed.

A database error is logged and skipped: the journal never stops the bot.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import discord
from discord.ext import commands, tasks

from vixen.config import get_settings
from vixen.db import get_session
from vixen.logging import get_logger
from vixen.services import journal_store as js
from vixen.services import server_snapshot as ss

log = get_logger(__name__)

REPORT_DAYS_MAX = 90


def parse_ids(text: str) -> set[int]:
    return {int(x) for x in text.replace(" ", "").split(",") if x.isdigit()}


def chunks(text: str, size: int = 1900) -> list[str]:
    """Split on line breaks into Discord-sized pieces."""
    out, cur = [], ""
    for line in text.splitlines():
        line = line[:size]
        if len(cur) + len(line) + 1 > size:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur)
    return out or ["(empty)"]


class Journal(commands.Cog):
    def __init__(self, bot: commands.Bot):
        s = get_settings()
        self.bot = bot
        self.owner_id = int(s.owner_user_id or 0)
        self.watched = parse_ids(s.journal_guilds or s.claude_managed_guilds)
        self.keep_days = max(1, int(s.journal_keep_days))

    async def cog_load(self) -> None:
        if self.watched:
            self.daily.start()

    async def cog_unload(self) -> None:
        self.daily.cancel()

    def watching(self, guild_id: int | None) -> bool:
        return guild_id is not None and guild_id in self.watched

    async def _write(self, what: str, fn) -> None:
        try:
            async with get_session() as s:
                await fn(s)
        except Exception:
            log.exception("journal_write_failed", what=what)

    async def event(self, guild_id: int, kind: str, summary: str, subject_id=None) -> None:
        await self._write(
            kind, lambda s: js.add_event(s, guild_id, kind, summary, subject_id=subject_id)
        )

    async def snapshot(self, g: discord.Guild) -> None:
        snap = ss.take(g)
        await self._write("snapshot", lambda s: js.save_snapshot(s, snap))

    # ------------------------------------------------------------------ listeners

    @commands.Cog.listener()
    async def on_message(self, m: discord.Message):
        if m.guild is None or not self.watching(m.guild.id):
            return
        await self._write(
            "message",
            lambda s: js.record_message(
                s,
                message_id=m.id,
                guild_id=m.guild.id,
                channel_id=m.channel.id,
                author_id=m.author.id,
                author_bot=m.author.bot,
                created_at=m.created_at,
                content=m.content,
            ),
        )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, p: discord.RawMessageUpdateEvent):
        if not self.watching(p.guild_id) or "content" not in p.data:
            return
        content = str(p.data.get("content") or "")
        await self._write("edit", lambda s: js.record_edit(s, p.message_id, content))
        await self.event(p.guild_id, "message_edit", f"in <#{p.channel_id}>", p.message_id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, p: discord.RawMessageDeleteEvent):
        if not self.watching(p.guild_id):
            return
        await self._write("delete", lambda s: js.record_delete(s, [p.message_id]))
        await self.event(p.guild_id, "message_delete", f"in <#{p.channel_id}>", p.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, p: discord.RawBulkMessageDeleteEvent):
        if not self.watching(p.guild_id):
            return
        ids = list(p.message_ids)
        await self._write("bulk_delete", lambda s: js.record_delete(s, ids))
        await self.event(p.guild_id, "bulk_delete", f"{len(ids)} messages in <#{p.channel_id}>")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if self.watching(member.guild.id):
            await self.event(member.guild.id, "member_join", str(member), member.id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if self.watching(member.guild.id):
            await self.event(member.guild.id, "member_leave", str(member), member.id)

    async def _layout(self, g: discord.Guild, kind: str, summary: str, sid: int) -> None:
        if not self.watching(g.id):
            return
        await self.event(g.id, kind, summary, sid)
        await self.snapshot(g)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, c):
        await self._layout(c.guild, "channel_create", f"#{c.name}", c.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, c):
        await self._layout(c.guild, "channel_delete", f"#{c.name}", c.id)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        await self._layout(after.guild, "channel_update", f"#{after.name}", after.id)

    @commands.Cog.listener()
    async def on_guild_role_create(self, r: discord.Role):
        await self._layout(r.guild, "role_create", f"@{r.name}", r.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, r: discord.Role):
        await self._layout(r.guild, "role_delete", f"@{r.name}", r.id)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        await self._layout(after.guild, "role_update", f"@{after.name}", after.id)

    # ------------------------------------------------------------------ daily

    @tasks.loop(hours=24)
    async def daily(self):
        for g in self.bot.guilds:
            if self.watching(g.id):
                await self.snapshot(g)
        await self._write("forget", lambda s: js.forget_old_text(s, self.keep_days))

    @daily.before_loop
    async def _wait_ready(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ reading

    async def report(self, g: discord.Guild, days: int = 7) -> str:
        """The "what changed" text for one server (used by !changes and the Claude bridge)."""
        days = max(1, min(int(days), REPORT_DAYS_MAX))
        since = datetime.now(UTC) - timedelta(days=days)
        async with get_session() as s:
            old = await js.latest_snapshot(s, g.id, at_or_before=since)
            if old is None:  # nothing that old: compare with the oldest we have in range
                old = await js.latest_snapshot(s, g.id)
            events = await js.events_since(s, g.id, since)
            counts = await js.message_counts_since(s, g.id, since)
        return ss.week_report(old[1] if old else None, ss.take(g), events, counts, days)

    @commands.command(name="changes", help="Owner only: what changed in a watched server.")
    async def changes(self, ctx: commands.Context, days: int = 7):
        if not self.owner_id or ctx.author.id != self.owner_id:
            return  # silent for everyone else
        guilds = [ctx.guild] if ctx.guild else [g for g in self.bot.guilds if self.watching(g.id)]
        guilds = [g for g in guilds if g is not None and self.watching(g.id)]
        none = discord.AllowedMentions.none()
        if not guilds:
            await ctx.reply("No watched server here.", allowed_mentions=none)
            return
        for g in guilds:
            try:
                text = await self.report(g, days)
            except Exception as e:
                log.exception("journal_report_failed")
                text = f"Couldn't read the journal for {g.name}: {type(e).__name__}"
            for part in chunks(text):
                await ctx.send(part, allowed_mentions=none)


async def setup(bot: commands.Bot):
    await bot.add_cog(Journal(bot))
