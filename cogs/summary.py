"""`/summary`: owner only. Summarise a channel's recent messages and save it to Alexandria.

    /summary [channel] [since] [limit]

- channel: a text channel or thread in this server (default: where you type it).
- since: how far back, like 6h, 2d, 1w, or a date like 2026-12-18 (UTC). Default 24h.
- limit: the most messages to read, newest first (default 300, at most 1000).

Vixen reads the messages, asks Claude for a summary that cites them as [n], writes the
note to sources/discord-summaries/ in Alexandria with every cited message linked, commits
just that note and the folder's README, pulls with --rebase and pushes. The reply is
ephemeral: only the owner sees it, and nothing is posted in the channel.

Only OWNER_USER_ID can run it, and only on a channel the owner can read themself.

    /archive start [channel]   /archive status   /archive stop

The whole history of a channel instead (services/channel_archive.py): it reads every message
since the channel began, caches them locally (outside git), summarises each month, then each
year, then the whole channel, and saves one folder of notes to Alexandria. It runs in the
background; a big channel takes hours. `/archive start` again after a stop or a restart picks
up where it left off. Owner only, ephemeral replies, nothing posted in the channel.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import shutil
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from vixen.config import get_settings
from vixen.logging import get_logger
from vixen.services import channel_archive as ca
from vixen.services import channel_summary as cs

log = get_logger(__name__)

LIMIT_DEFAULT = 300
LIMIT_MAX = 1000
REPLY_MAX = 1900

Summariser = Callable[[str], Awaitable[str]]
Saver = Callable[[Path, str, str, str, str], cs.Saved]


def default_alexandria() -> Path:
    return Path.home() / "Github Stuff" / "alexandria"


def default_archive_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "archives"


async def can_read(channel, owner_id: int) -> bool:
    """True if the owner, as a member of the channel's server, can read its history."""
    g = getattr(channel, "guild", None)
    if g is None or not owner_id:
        return False
    member = g.get_member(owner_id)
    if member is None:
        try:
            member = await g.fetch_member(owner_id)
        except (discord.NotFound, discord.HTTPException):
            return False
    p = channel.permissions_for(member)
    return bool(p.view_channel and p.read_message_history)


async def claude_call(system: str, prompt: str, model: str = "") -> str:
    # The bridge's env filter (no token, no DB URLs) and process-tree kill, so there is
    # one list of what the Claude subprocess may see. Imported by name because mypy
    # checks `cogs` as loose files, not as a package.
    bridge = importlib.import_module("cogs.claude_bridge")
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("the claude CLI isn't installed on this PC")
    return await cs.summarise_claude(
        prompt, exe, bridge.claude_env(os.environ), bridge.kill_tree, system=system, model=model
    )


def to_line(m: discord.Message) -> cs.Line | None:
    """A message as a numbered-later line; None for messages with nothing to read."""
    text = m.clean_content or ""
    names = [a.filename for a in getattr(m, "attachments", []) or []]
    if names:
        text = (text + " " if text else "") + " ".join(f"[attachment: {n}]" for n in names)
    if not text.strip():
        return None
    who = getattr(m.author, "display_name", None) or str(m.author)
    if getattr(m.author, "bot", False):
        who += " (bot)"
    when = m.created_at if m.created_at.tzinfo else m.created_at.replace(tzinfo=UTC)
    return cs.Line(0, when.astimezone(UTC), who, text, m.jump_url)


def split(text: str, size: int = REPLY_MAX) -> list[str]:
    """Discord-sized pieces, split at line breaks; a line longer than `size` is cut."""
    pieces = [p[i : i + size] for p in text.split("\n") for i in range(0, max(len(p), 1), size)]
    out, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) + 1 > size:
            out.append(cur)
            cur = ""
        cur += p + "\n"
    if cur.strip():
        out.append(cur)
    return out or ["(empty)"]


class Summary(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        *,
        summariser: Summariser | None = None,
        saver: Saver | None = None,
        repo: Path | None = None,
    ):
        s = get_settings()
        self.bot = bot
        self.owner_id = int(s.owner_user_id or 0)
        self.repo = repo or (Path(s.alexandria_dir) if s.alexandria_dir else default_alexandria())
        self.summariser = summariser or self._claude
        self.saver = saver or cs.save_note
        self.lock = asyncio.Lock()  # one summary (one Claude call, one git push) at a time

    async def _claude(self, prompt: str) -> str:
        return await claude_call(cs.SYSTEM, prompt)

    async def owner_can_read(self, channel) -> bool:
        return await can_read(channel, self.owner_id)

    @app_commands.command(
        name="summary",
        description="Owner only: summarise a channel's recent messages and save it to Alexandria.",
    )
    @app_commands.describe(
        channel="Channel or thread to read (default: this one)",
        since="How far back: 6h, 2d, 1w, or a date like 2026-12-18 (default 24h)",
        limit=f"Most messages to read, newest first (default {LIMIT_DEFAULT})",
    )
    async def summary(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.Thread | None = None,
        since: str = cs.DEFAULT_SINCE,
        limit: app_commands.Range[int, 10, LIMIT_MAX] = LIMIT_DEFAULT,
    ):
        none = discord.AllowedMentions.none()
        if not self.owner_id or interaction.user.id != self.owner_id:
            await interaction.response.send_message("Owner only.", ephemeral=True)
            return
        target = channel or interaction.channel
        if getattr(target, "guild", None) is None or not hasattr(target, "history"):
            await interaction.response.send_message(
                "Pick a text channel or thread in a server.", ephemeral=True
            )
            return
        now = datetime.now(UTC)
        try:
            start = cs.parse_since(since, now)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        if not await self.owner_can_read(target):
            await interaction.response.send_message(
                "You can't read that channel yourself, so I won't summarise it.", ephemeral=True
            )
            return
        if self.lock.locked():
            await interaction.response.send_message(
                "Another summary is still running. Try again in a minute.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            text = await self.run(target, start, now, int(limit))
        for part in split(text):
            await interaction.followup.send(part, ephemeral=True, allowed_mentions=none)

    async def run(self, target, start: datetime, now: datetime, limit: int) -> str:
        """Read, summarise, save. Returns the reply for the owner."""
        place = f"#{target.name} in {target.guild.name}"
        try:
            msgs = [m async for m in target.history(limit=limit, after=start, oldest_first=False)]
        except discord.Forbidden:
            return f"I can't read the history of {place}."
        except discord.HTTPException as e:
            return f"Discord wouldn't give me the messages ({e.status}). Nothing saved."
        msgs.sort(key=lambda m: m.created_at)
        lines = [x for x in (to_line(m) for m in msgs) if x is not None]
        if not lines:
            return f"No messages in {place} since {start:%Y-%m-%d %H:%M} UTC. Nothing saved."
        read = len(lines)
        lines = cs.fit(lines)
        try:
            body = await self.summariser(cs.prompt_for(place, start, now, lines))
        except Exception as e:  # the CLI failing must not take the command down
            log.exception("summary_failed")
            return f"The summary failed ({type(e).__name__}: {str(e)[:200]}). Nothing saved."
        note = cs.render(place, start, now, body, lines, read=read, made=now)
        name = cs.note_name(target.guild.name, target.name, now)
        chan, server = cs.one_line(target.name), cs.one_line(target.guild.name)
        index = f"{now:%Y-%m-%d %H:%M} UTC: #{chan} in {server}, {len(lines)} messages"
        message = f"Discord summary: #{chan}, {now:%Y-%m-%d %H:%M} UTC"
        try:
            saved = await asyncio.to_thread(self.saver, self.repo, name, note, index, message)
        except Exception as e:
            log.exception("summary_save_failed")
            saved = cs.Saved("", "", False, f"{type(e).__name__}: {str(e)[:200]}")
        if saved.pushed:
            where = f"Saved to Alexandria: `{saved.path}` (commit {saved.commit}, pushed)."
        elif saved.commit:
            where = f"Saved and committed as {saved.commit}, but not pushed: {saved.note}"
        elif saved.path:
            where = f"Written to `{saved.path}`, not committed: {saved.note}"
        else:
            where = f"Not saved: {saved.note}"
        cut = "" if len(lines) == read else f" (the newest {len(lines)} fit)"
        head = f"**{place}**, {cs.span_text(start, now)}, {read} messages{cut}\n\n"
        return head + body.strip() + "\n\n" + where


class Archive(commands.Cog):
    """`/archive start|status|stop`: one channel's whole history, one run at a time."""

    archive = app_commands.Group(
        name="archive", description="Owner only: summarise a channel's whole history"
    )

    def __init__(
        self,
        bot: commands.Bot,
        *,
        call: ca.Call | None = None,
        saver: ca.Saver | None = None,
        repo: Path | None = None,
        cache: Path | None = None,
    ):
        s = get_settings()
        self.bot = bot
        self.owner_id = int(s.owner_user_id or 0)
        self.repo = repo or (Path(s.alexandria_dir) if s.alexandria_dir else default_alexandria())
        self.cache = cache or (Path(s.archive_dir) if s.archive_dir else default_archive_dir())
        self.model, self.rollup_model = s.archive_model, s.archive_rollup_model
        self.call: ca.Call = call or claude_call
        self.saver = saver or ca.save_archive
        self.task: asyncio.Task | None = None
        self.progress: ca.Progress | None = None
        self.place = ""

    async def cog_unload(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()

    async def _owner(self, interaction: discord.Interaction) -> bool:
        if self.owner_id and interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("Owner only.", ephemeral=True)
        return False

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    @archive.command(name="start", description="Owner only: archive a channel's whole history")
    @app_commands.describe(
        channel="Channel or thread to archive (default: this one)",
        years="Only these years, like 2021, 2021,2023 or 2021-2023 (default: all)",
    )
    async def start(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.Thread | None = None,
        years: str = "",
    ):
        if not await self._owner(interaction):
            return
        target: Any = channel or interaction.channel
        if getattr(target, "guild", None) is None or not hasattr(target, "history"):
            await interaction.response.send_message(
                "Pick a text channel or thread in a server.", ephemeral=True
            )
            return
        try:
            picked = ca.parse_years(years)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        if not await can_read(target, self.owner_id):
            await interaction.response.send_message(
                "You can't read that channel yourself, so I won't archive it.", ephemeral=True
            )
            return
        if self.running():
            await interaction.response.send_message(
                f"Already archiving {self.place}. See `/archive status`.", ephemeral=True
            )
            return
        place = ca.Place(target.guild.name, target.name, target.id)
        self.place, self.progress = place.name, ca.Progress()
        self.task = asyncio.create_task(self._job(target, place, self.progress, picked))
        await interaction.response.send_message(
            f"Started archiving {place.name}"
            + (f" ({', '.join(sorted(picked))} only)" if picked else "")
            + ". I read the history first, then summarise "
            "it month by month; a busy channel takes hours. `/archive status` shows progress. "
            "If it stops or Vixen restarts, `/archive start` on the same channel picks up "
            "where it left off.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def history(self, target) -> ca.History:
        def pages(after: int | None):
            start = discord.Object(id=after) if after else None
            return target.history(limit=None, after=start, oldest_first=True)

        return pages

    async def _job(
        self, target, place: ca.Place, progress: ca.Progress, years: set[str] | None = None
    ) -> None:
        store = ca.Store(self.cache, place.channel_id)
        try:
            await ca.run(
                place,
                store,
                self.history(target),
                self.call,
                self.model,
                progress,
                self.repo,
                self.saver,
                rollup_model=self.rollup_model,
                years=years or None,
            )
        except asyncio.CancelledError:
            progress.stage, progress.note = "stopped", "`/archive start` resumes it."
            raise
        except discord.Forbidden:
            progress.stage, progress.note = "failed", "I can't read that channel's history."
        except Exception as e:
            log.exception("archive_failed")
            progress.stage = "failed"
            progress.note = (
                f"{type(e).__name__}: {str(e)[:200]}. What finished is cached; "
                "`/archive start` resumes it."
            )

    @archive.command(name="status", description="Owner only: how the archive run is going")
    async def status(self, interaction: discord.Interaction):
        if not await self._owner(interaction):
            return
        text = self.progress.text(self.place) if self.progress else "No archive run yet."
        await interaction.response.send_message(
            text[:REPLY_MAX], ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @archive.command(name="stop", description="Owner only: stop the archive run (resumable)")
    async def stop(self, interaction: discord.Interaction):
        if not await self._owner(interaction):
            return
        if not self.running():
            await interaction.response.send_message("Nothing is running.", ephemeral=True)
            return
        assert self.task is not None
        self.task.cancel()
        await interaction.response.send_message(
            f"Stopping the archive of {self.place}. What finished is kept; "
            "`/archive start` resumes it.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Summary(bot))
    await bot.add_cog(Archive(bot))
