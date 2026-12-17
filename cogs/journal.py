"""The journal: Vixen's memory of what happens in the servers it watches.

Architect phase 1, read-only. Nothing here changes a server.

- Records messages, edits, deletes, member joins and leaves, and channel and
  role changes, for the servers in JOURNAL_GUILDS only (by default the
  Claude-managed ones). Other servers are never recorded.
- Writes go through a bounded queue and are saved in batches, so a slow or
  down database never stalls the bot: when the queue is full, new entries are
  dropped and counted in the log.
- Takes a layout snapshot (roles, channels, permissions) once a day, and 30
  seconds after the last channel or role change (a reorder fires many updates;
  only one snapshot follows). A snapshot is stored only when something differs.
- Privacy: message text isn't stored at all unless JOURNAL_KEEP_TEXT is on
  (the reports only count messages). When it is, a deleted message's text is
  dropped at once, an edit never brings text back, and the rest is dropped
  after JOURNAL_KEEP_DAYS. Rows (counts) and events are deleted after
  JOURNAL_RETAIN_DAYS; one snapshot older than that is kept as a baseline.
- `!changes [days]` (owner only): what changed, always sent by DM, because it
  names private channels and permissions.

A database error is logged and skipped: the journal never stops the bot.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord.ext import commands, tasks

from vixen.config import get_settings
from vixen.db import get_session
from vixen.logging import get_logger
from vixen.services import journal_store as js
from vixen.services import server_snapshot as ss

log = get_logger(__name__)

REPORT_DAYS_MAX = 90
QUEUE_MAX = 2000  # pending writes; beyond this, new ones are dropped
BATCH_MAX = 200
BATCH_TIMEOUT = 30.0  # seconds a batch may take before it's given up (hung connection)
SNAPSHOT_DELAY = 30.0  # seconds after the last layout change
REPORT_TIMEOUT = 5.0  # seconds the Claude bridge waits for the report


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


def _ow(c) -> dict:
    return {getattr(k, "id", k): v.pair() for k, v in getattr(c, "overwrites", {}).items()}


def channel_changes(before, after) -> list[str]:
    """What really changed on a channel; position-only moves (reorders) are not changes."""
    out = []
    if before.name != after.name:
        out.append(f"#{before.name} renamed to #{after.name}")
    if getattr(before, "topic", None) != getattr(after, "topic", None):
        out.append(f"#{after.name} topic changed")
    if getattr(before, "category_id", None) != getattr(after, "category_id", None):
        out.append(f"#{after.name} moved to another category")
    if _ow(before) != _ow(after):
        out.append(f"#{after.name} permissions changed")
    return out


def role_changes(before, after) -> list[str]:
    out = []
    if before.name != after.name:
        out.append(f"@{before.name} renamed to @{after.name}")
    if before.permissions != after.permissions:
        out.append(f"@{after.name} permissions changed")
    for k in ("color", "hoist", "mentionable"):
        if getattr(before, k) != getattr(after, k):
            out.append(f"@{after.name} {k} changed")
    return out


class Journal(commands.Cog):
    keep_text = False
    queue: asyncio.Queue | None = None
    worker: asyncio.Task | None = None
    dropped = 0

    def __init__(self, bot: commands.Bot):
        s = get_settings()
        self.bot = bot
        self.owner_id = int(s.owner_user_id or 0)
        self.watched = parse_ids(s.journal_guilds or s.claude_managed_guilds)
        self.keep_days = max(1, int(s.journal_keep_days))
        self.keep_text = bool(s.journal_keep_text)
        self.retain_days = max(self.keep_days, int(s.journal_retain_days))
        self.pending_snaps: dict[int, asyncio.TimerHandle] = {}

    async def cog_load(self) -> None:
        if self.watched:
            self.daily.start()

    async def cog_unload(self) -> None:
        self.daily.cancel()
        if self.worker is not None:
            self.worker.cancel()
        for h in getattr(self, "pending_snaps", {}).values():
            h.cancel()

    def watching(self, guild_id: int | None) -> bool:
        return guild_id is not None and guild_id in self.watched

    # ------------------------------------------------------------------ writing

    def _write(self, what: str, fn) -> None:
        """Queue a write. Never blocks; drops it if the database is far behind."""
        if self.queue is None:
            self.queue = asyncio.Queue(maxsize=QUEUE_MAX)
        if self.worker is None or self.worker.done():
            self.worker = asyncio.get_running_loop().create_task(self._drain())
        try:
            self.queue.put_nowait((what, fn))
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped % 100 == 1:
                log.warning("journal_queue_full", dropped=self.dropped)

    async def _drain(self) -> None:
        assert self.queue is not None
        while True:
            batch = [await self.queue.get()]
            while len(batch) < BATCH_MAX and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            try:
                await asyncio.wait_for(self._save(batch), timeout=BATCH_TIMEOUT)
            except Exception:
                log.exception("journal_batch_failed", size=len(batch))
            finally:
                for _ in batch:
                    self.queue.task_done()

    async def _save(self, batch) -> None:
        async with get_session() as s:
            for what, fn in batch:
                try:
                    async with s.begin_nested():
                        await fn(s)
                except Exception:
                    log.exception("journal_write_failed", what=what)

    async def flush(self) -> None:
        """Wait until every queued write is done (tests, shutdown)."""
        if self.queue is not None:
            await self.queue.join()

    def event(self, guild_id: int, kind: str, summary: str, subject_id=None) -> None:
        self._write(kind, lambda s: js.add_event(s, guild_id, kind, summary, subject_id=subject_id))

    def snapshot_soon(self, g: discord.Guild, delay: float = SNAPSHOT_DELAY) -> None:
        """One snapshot `delay` seconds after the last layout change in that server."""
        old = self.pending_snaps.pop(g.id, None)
        if old is not None:
            old.cancel()
        loop = asyncio.get_running_loop()
        self.pending_snaps[g.id] = loop.call_later(delay, self._snapshot_now, g)

    def _snapshot_now(self, g: discord.Guild) -> None:
        self.pending_snaps.pop(g.id, None)
        try:
            snap = ss.take(g)
        except Exception:
            log.exception("journal_snapshot_failed")
            return
        self._write("snapshot", lambda s: js.save_snapshot(s, snap))

    # ------------------------------------------------------------------ listeners

    @commands.Cog.listener()
    async def on_message(self, m: discord.Message):
        if m.guild is None or not self.watching(m.guild.id):
            return
        row: dict[str, Any] = dict(
            message_id=m.id,
            guild_id=m.guild.id,
            channel_id=m.channel.id,
            author_id=m.author.id,
            author_bot=m.author.bot,
            created_at=m.created_at,
            content=m.content if self.keep_text else None,
        )
        self._write("message", lambda s: js.record_message(s, **row))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, p: discord.RawMessageUpdateEvent):
        if not self.watching(p.guild_id) or "content" not in p.data:
            return
        if not p.data.get("edited_timestamp"):
            return  # a link preview or embed update, not an edit
        content = str(p.data.get("content") or "")
        gid, cid, mid = p.guild_id, p.channel_id, p.message_id

        async def edit(s):
            before = await js.record_edit(s, mid, content)
            if before != content:
                await js.add_event(s, gid, "message_edit", f"in <#{cid}>", mid)

        self._write("edit", edit)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, p: discord.RawMessageDeleteEvent):
        if p.guild_id is None or not self.watching(p.guild_id):
            return
        mid = p.message_id
        self._write("delete", lambda s: js.record_delete(s, [mid]))
        self.event(p.guild_id, "message_delete", f"in <#{p.channel_id}>", mid)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, p: discord.RawBulkMessageDeleteEvent):
        if p.guild_id is None or not self.watching(p.guild_id):
            return
        ids = list(p.message_ids)
        self._write("bulk_delete", lambda s: js.record_delete(s, ids))
        self.event(p.guild_id, "bulk_delete", f"{len(ids)} messages in <#{p.channel_id}>")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if self.watching(member.guild.id):
            self.event(member.guild.id, "member_join", str(member), member.id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if self.watching(member.guild.id):
            self.event(member.guild.id, "member_leave", str(member), member.id)

    def _layout(self, g, kind: str, summaries: list[str], sid: int) -> None:
        if not self.watching(g.id) or not summaries:
            return
        for text in summaries:
            self.event(g.id, kind, text, sid)
        self.snapshot_soon(g)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, c):
        self._layout(c.guild, "channel_create", [f"#{c.name}"], c.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, c):
        self._layout(c.guild, "channel_delete", [f"#{c.name}"], c.id)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        self._layout(after.guild, "channel_update", channel_changes(before, after), after.id)

    @commands.Cog.listener()
    async def on_guild_role_create(self, r: discord.Role):
        self._layout(r.guild, "role_create", [f"@{r.name}"], r.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, r: discord.Role):
        self._layout(r.guild, "role_delete", [f"@{r.name}"], r.id)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        self._layout(after.guild, "role_update", role_changes(before, after), after.id)

    # ------------------------------------------------------------------ daily

    @tasks.loop(hours=24)
    async def daily(self):
        for g in self.bot.guilds:
            if self.watching(g.id):
                self._snapshot_now(g)
        keep, retain = self.keep_days, self.retain_days

        async def tidy(s):
            await js.forget_old_text(s, keep)
            await js.prune(s, retain)

        self._write("tidy", tidy)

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
            if old is None:  # nothing that old: compare with the first one in the window
                old = await js.oldest_snapshot_since(s, g.id, since)
            events = await js.events_since(s, g.id, since)
            counts = await js.message_counts_since(s, g.id, since)
        return ss.week_report(old[1] if old else None, ss.take(g), events, counts, days)

    async def report_quick(self, g: discord.Guild, days: int = 7) -> str:
        """`report` with a time limit, for callers that must not wait on a slow database."""
        return await asyncio.wait_for(self.report(g, days), timeout=REPORT_TIMEOUT)

    @commands.command(name="changes", help="Owner only: what changed in a watched server (by DM).")
    async def changes(self, ctx: commands.Context, days: int = 7):
        if not self.owner_id or ctx.author.id != self.owner_id:
            return  # silent for everyone else
        guilds = [ctx.guild] if ctx.guild else [g for g in self.bot.guilds if self.watching(g.id)]
        guilds = [g for g in guilds if g is not None and self.watching(g.id)]
        none = discord.AllowedMentions.none()
        if not guilds:
            await ctx.author.send("No watched server there.", allowed_mentions=none)
            return
        if ctx.guild is not None:
            # The report names private channels and permissions: never in public.
            await ctx.reply("Sent to your DMs.", mention_author=False, allowed_mentions=none)
        for g in guilds:
            try:
                text = await self.report(g, days)
            except Exception as e:
                log.exception("journal_report_failed")
                text = f"Couldn't read the journal for {g.name}: {type(e).__name__}"
            for part in chunks(text):
                await ctx.author.send(part, allowed_mentions=none)


async def setup(bot: commands.Bot):
    await bot.add_cog(Journal(bot))
