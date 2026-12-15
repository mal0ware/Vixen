"""Find images the server owner posted in a Discord server, using Vixen's bot token.

    python scripts/find_owner_photos.py --guild "council penitentiary" --out PATH

Signs in as Vixen over Discord's REST API only (no gateway connection, so a
Vixen process already running elsewhere is not disturbed). It reads the token
from DISCORD_TOKEN in .env and never prints it.

For every text channel, voice-channel chat and thread the bot can read, it
walks the full message history and keeps messages written by the server owner
(or --user-id) that carry image attachments. Each image is saved to --out, and
index.csv records when and where it was posted, with a link to the message.

Nothing here decides who is in a photo. The person confirms that by hand.

Needs the Message Content intent turned on for the bot in the Developer
Portal. Without it, Discord returns other people's messages with no
attachments, and the scan finds nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
import re
import sys
from pathlib import Path

import aiohttp
import discord

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".bmp", ".tiff"}


def load_token(env_path: Path) -> str:
    token = os.environ.get("DISCORD_TOKEN", "")
    if not token and env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("DISCORD_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not token:
        sys.exit("No DISCORD_TOKEN in the environment or .env")
    return token


def is_image(a: discord.Attachment) -> bool:
    if a.content_type and a.content_type.startswith("image/"):
        return True
    return Path(a.filename).suffix.lower() in IMAGE_EXT


async def save_with_retry(a: discord.Attachment, dest: Path, tries: int = 4) -> bool:
    for n in range(tries):
        try:
            await a.save(dest)
            return True
        except (TimeoutError, aiohttp.ClientError, discord.HTTPException):
            dest.unlink(missing_ok=True)  # noqa: ASYNC240
            await asyncio.sleep(2 * (n + 1))
    return False


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:60]


MESSAGE_TYPES = {0, 2, 5, 10, 11, 12, 13}  # text, voice, news, threads, stage
THREAD_PARENTS = {0, 5, 15, 16}  # text, news, forum, media


class Chan:
    """A channel or thread by ID and name.

    Built from raw API data so channel types newer than the installed
    discord.py (which make guild.fetch_channels() fail) don't stop the scan.
    """

    def __init__(self, client: discord.Client, guild_id: int, cid: int, name: str):
        self.id, self.name = cid, name or str(cid)
        self._ch = client.get_partial_messageable(cid, guild_id=guild_id)

    def history(self, **kw):
        return self._ch.history(**kw)


async def readable_channels(client: discord.Client, guild: discord.Guild) -> list[Chan]:
    http = client.http
    raw = await http.get_all_guild_channels(guild.id)
    out: list[Chan] = []
    for d in raw:
        cid, t = int(d["id"]), d.get("type")
        if t in MESSAGE_TYPES:
            out.append(Chan(client, guild.id, cid, d.get("name", "")))
        if t in THREAD_PARENTS:
            before = None
            while True:
                try:
                    page = await http.get_public_archived_threads(cid, before=before, limit=100)
                except (discord.Forbidden, discord.HTTPException):
                    break
                threads = page.get("threads", [])
                for th in threads:
                    out.append(Chan(client, guild.id, int(th["id"]), th.get("name", "")))
                if not page.get("has_more") or not threads:
                    break
                before = threads[-1]["thread_metadata"]["archive_timestamp"]
    try:
        active = await http.get_active_threads(guild.id)
        for th in active.get("threads", []):
            out.append(Chan(client, guild.id, int(th["id"]), th.get("name", "")))
    except (discord.Forbidden, discord.HTTPException):
        pass
    seen, uniq = set(), []
    for ch in out:
        if ch.id not in seen:
            seen.add(ch.id)
            uniq.append(ch)
    return uniq


async def run(args: argparse.Namespace) -> None:
    client = discord.Client(intents=discord.Intents.none())
    await client.login(load_token(Path(args.env)))
    try:
        guilds = [g async for g in client.fetch_guilds(limit=None)]
        match = [g for g in guilds if args.guild.lower() in g.name.lower()]
        if len(match) != 1:
            names = ", ".join(g.name for g in guilds)
            sys.exit(f"Expected one server matching {args.guild!r}; the bot is in: {names}")
        guild = await client.fetch_guild(match[0].id)
        user_id = args.user_id or guild.owner_id
        print(f"Server: {guild.name}  |  looking for images posted by user {user_id}")

        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240
        rows, owner_msgs, skipped, failed = [], 0, [], []
        for ch in await readable_channels(client, guild):
            found_here = 0
            try:
                async for msg in ch.history(limit=None, oldest_first=True):
                    if msg.author.id != user_id:
                        continue
                    owner_msgs += 1
                    for i, a in enumerate(msg.attachments):
                        if not is_image(a):
                            continue
                        stamp = msg.created_at.strftime("%Y-%m-%d_%H%M%S")
                        ext = Path(a.filename).suffix.lower() or ".jpg"
                        name = f"{stamp}_{safe(ch.name)}_{msg.id}_{i}{ext}"
                        dest = out / name
                        if not dest.exists() and not await save_with_retry(a, dest):
                            failed.append(msg.jump_url)
                            continue
                        rows.append(
                            {
                                "file": name,
                                "posted_utc": msg.created_at.isoformat(),
                                "channel": ch.name,
                                "original_name": a.filename,
                                "width": a.width,
                                "height": a.height,
                                "bytes": a.size,
                                "caption": (msg.content or "")[:200],
                                "link": msg.jump_url,
                            }
                        )
                        found_here += 1
            except (discord.Forbidden, discord.NotFound):
                skipped.append(ch.name)
                continue
            if found_here:
                print(f"  #{ch.name}: {found_here} image(s)")

        with open(out / "index.csv", "w", newline="", encoding="utf-8") as f:  # noqa: ASYNC230
            w = csv.DictWriter(
                f,
                fieldnames=[
                    "file",
                    "posted_utc",
                    "channel",
                    "original_name",
                    "width",
                    "height",
                    "bytes",
                    "caption",
                    "link",
                ],
            )
            w.writeheader()
            w.writerows(rows)
        print(f"Messages by that user: {owner_msgs}  |  images saved: {len(rows)}  ->  {out}")
        if skipped:
            print(f"No access to {len(skipped)} channel(s): {', '.join(skipped)}")
        if failed:
            print(f"{len(failed)} image(s) would not download; their links:")
            for link in failed:
                print("  " + link)
        if owner_msgs and not rows:
            print(
                "Messages were found but none had images. If you know you posted some, "
                "check that the Message Content intent is on for this bot."
            )
    finally:
        await client.close()


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--guild", required=True, help="part of the server name")
    p.add_argument("--out", required=True, help="folder to save images in (keep it out of git)")
    p.add_argument("--user-id", type=int, default=0, help="whose images; default the server owner")
    p.add_argument("--env", default=".env")
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()
