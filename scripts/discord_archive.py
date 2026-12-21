"""Archive a whole channel from the command line, without restarting the bot.

    python scripts/discord_archive.py --guild "Example" --channel general
        [--years 2021] [--env PATH] [--repo PATH | --out DIR] [--cache DIR]
        [--model haiku] [--rollup-model sonnet]
        [--fetch-only] [--estimate]

The same run as `/archive start` (services/channel_archive.py): read the full history,
cache it, summarise by month, year and overall, save to Alexandria. Rerun the same command
to resume after a stop.

Signs in as Vixen over REST only (no gateway, so the running bot is not disturbed) with
DISCORD_TOKEN from .env, never printed. It only reads Discord: nothing is posted. It refuses
a channel the owner (OWNER_USER_ID) can't read themself.

--out DIR writes the notes to a folder instead of committing them to Alexandria.
--years limits the run to those years (2021, 2021,2023, 2021-2023): it fetches only up to
the end of the last one and saves their notes without a whole-channel overview. Months use
--model (Haiku by default), years and the overview --rollup-model (Sonnet).
--fetch-only stops after caching the history. --estimate prints the number of Claude calls
the cached history needs, then stops.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import os
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from find_owner_photos import load_token  # noqa: E402

from vixen.services import channel_archive as ca  # noqa: E402
from vixen.services import channel_summary as cs  # noqa: E402


def env_value(env_path: Path, name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


async def known_channels(client: discord.Client, guild: discord.Guild) -> list:
    """The server's channels, skipping types this discord.py doesn't know yet (which make
    guild.fetch_channels() fail outright)."""
    out = []
    for d in await client.http.get_all_guild_channels(guild.id):
        factory, _ = discord.channel._guild_channel_factory(d["type"])
        if factory is not None:
            out.append(factory(state=client._connection, guild=guild, data=d))
    return out


async def find_channel(client: discord.Client, guild_name: str, channel: str):
    """The server matching `guild_name` and its channel named (or with the ID) `channel`.

    A text channel wins over a voice channel's chat of the same name."""
    guilds = [g async for g in client.fetch_guilds(limit=None)]
    match = [g for g in guilds if guild_name.lower() in g.name.lower()]
    if len(match) != 1:
        sys.exit(f"Expected one server matching {guild_name!r}; found {[g.name for g in match]}")
    guild = await client.fetch_guild(match[0].id)
    want = channel.lstrip("#").lower()
    chans = [
        c
        for c in await known_channels(client, guild)
        if hasattr(c, "history") and (str(c.id) == want or c.name.lower() == want)
    ]
    if len(chans) > 1:
        chans = [c for c in chans if isinstance(c, discord.TextChannel)] or chans
    if len(chans) != 1:
        sys.exit(f"Expected one readable channel {channel!r} in {guild.name}; found {len(chans)}")
    return guild, chans[0]


def write_out(out: Path, files: dict[str, str]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8")


async def main_async(a: argparse.Namespace) -> int:
    env_path = Path(a.env)
    owner = int(env_value(env_path, "OWNER_USER_ID") or 0)
    if not owner:
        sys.exit("No OWNER_USER_ID in the environment or .env")
    client = discord.Client(intents=discord.Intents.none())
    await client.login(load_token(env_path))
    try:
        guild, ch = await find_channel(client, a.guild, a.channel)
        try:
            member = await guild.fetch_member(owner)
        except discord.NotFound:
            sys.exit("The owner isn't a member of that server.")
        p = ch.permissions_for(member)
        if not (p.view_channel and p.read_message_history):
            sys.exit("The owner can't read that channel, so it won't be archived.")
        place = ca.Place(guild.name, ch.name, ch.id)
        store = ca.Store(Path(a.cache), ch.id)
        progress = ca.Progress()

        def pages(after: int | None):
            start = discord.Object(id=after) if after else None
            return ch.history(limit=None, after=start, oldest_first=True)

        years = ca.parse_years(a.years)
        until = datetime(int(max(years)) + 1, 1, 1, tzinfo=UTC) if years else None
        t0 = time.monotonic()
        if a.fetch_only or a.estimate:
            n = await ca.fetch(store, pages, progress, until=until)
            secs = time.monotonic() - t0
            msgs = [m for m in store.load() if not years or f"{m.when:%Y}" in years]
            print(f"{place.name}: {n:,} new, {len(msgs):,} cached, fetch took {secs:.1f}s")
            if a.estimate and msgs:
                lines = {k: ca.lines_for(v) for k, v in ca.by_month(msgs).items()}
                lines = {k: v for k, v in lines.items() if v}
                chars = sum(ca.cost(x) for v in lines.values() for x in v)
                print(
                    f"{len(lines)} months, {chars:,} characters of messages, "
                    f"{ca.plan_calls(lines, ca.CHUNK_BUDGET, not years)} Claude calls"
                )
            return 0

        bridge = importlib.import_module("cogs.claude_bridge")
        exe = shutil.which("claude")
        if not exe:
            sys.exit("The claude CLI isn't installed.")

        async def call(system: str, prompt: str, model: str) -> str:
            t = time.monotonic()
            out = await cs.summarise_claude(
                prompt,
                exe,
                bridge.claude_env(os.environ),
                bridge.kill_tree,
                system=system,
                model=model,
            )
            print(
                f"  call {progress.calls_done + 1}/{progress.calls_total} ({model}): "
                f"{len(prompt):,} chars in {time.monotonic() - t:.0f}s",
                flush=True,
            )
            return out

        repo = None if a.out else Path(a.repo)
        files = await ca.run(
            place,
            store,
            pages,
            call,
            a.model,
            progress,
            repo,
            rollup_model=a.rollup_model,
            years=years or None,
        )
        if a.out:
            await asyncio.to_thread(write_out, Path(a.out), files)
            print(f"Wrote {len(files)} notes to {a.out}")
        print(progress.text(place.name))
        print(f"Total {time.monotonic() - t0:.0f}s")
        return 0 if progress.stage in ("done",) else 1
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--guild", required=True)
    p.add_argument("--channel", required=True, help="name or channel ID")
    p.add_argument("--env", default=str(ROOT / ".env"))
    p.add_argument("--repo", default=str(Path.home() / "Github Stuff" / "alexandria"))
    p.add_argument("--out", default="")
    p.add_argument("--cache", default=str(ROOT / "data" / "archives"))
    p.add_argument("--years", default="", help="like 2021, 2021,2023 or 2021-2023")
    p.add_argument("--model", default="haiku", help="model for the months")
    p.add_argument("--rollup-model", default="sonnet", help="model for years and overview")
    p.add_argument("--fetch-only", action="store_true")
    p.add_argument("--estimate", action="store_true")
    a = p.parse_args(argv)
    return asyncio.run(main_async(a))


if __name__ == "__main__":
    sys.exit(main())
