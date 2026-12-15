"""Read-only Discord message index, using Vixen's bot token.

    python scripts/discord_index.py sync   --db PATH [--guild NAME]
    python scripts/discord_index.py search --db PATH "query" [--channel X] [--author X]
                                           [--since 2023-01-01] [--until 2024-01-01] [--limit 30]
    python scripts/discord_index.py stats  --db PATH

`sync` signs in over REST only (no gateway, so a running Vixen is not
disturbed), walks every channel and thread the bot can read in each server it
is in, and stores the text of every message in a local SQLite database with a
full-text index. It is incremental: each channel remembers the newest message
it has stored, and later runs fetch only what is newer.

It only reads. It never posts, reacts or edits. The token comes from
DISCORD_TOKEN in the environment or .env and is never printed.

Keep the database out of git: it holds other people's messages.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path

import discord

sys.path.insert(0, str(Path(__file__).resolve().parent))
from find_owner_photos import load_token, readable_channels

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY,
    guild_id    INTEGER, guild TEXT,
    channel_id  INTEGER, channel TEXT,
    author_id   INTEGER, author TEXT,
    created_utc TEXT,
    content     TEXT,
    attachments INTEGER,
    reply_to    INTEGER,
    link        TEXT
);
CREATE INDEX IF NOT EXISTS ix_msg_chan_time ON messages(channel_id, created_utc);
CREATE INDEX IF NOT EXISTS ix_msg_author ON messages(author_id);
CREATE TABLE IF NOT EXISTS channels (
    channel_id INTEGER PRIMARY KEY, guild_id INTEGER, name TEXT, last_id INTEGER
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content, content='messages', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
"""


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


async def sync(args: argparse.Namespace) -> None:
    db = connect(args.db)
    client = discord.Client(intents=discord.Intents.none())
    await client.login(load_token(Path(args.env)))
    try:
        guilds = [g async for g in client.fetch_guilds(limit=None)]
        if args.guild:
            guilds = [g for g in guilds if args.guild.lower() in g.name.lower()]
        for g in guilds:
            guild = await client.fetch_guild(g.id)
            total = 0
            for ch in await readable_channels(client, guild):
                row = db.execute(
                    "SELECT last_id FROM channels WHERE channel_id=?", (ch.id,)
                ).fetchone()
                after = discord.Object(id=row[0]) if row and row[0] else None
                last_id, n, batch = row[0] if row else None, 0, []
                try:
                    async for m in ch.history(limit=None, after=after, oldest_first=True):
                        ref = m.reference.message_id if m.reference else None
                        batch.append(
                            (
                                m.id,
                                guild.id,
                                guild.name,
                                ch.id,
                                ch.name,
                                m.author.id,
                                str(m.author),
                                m.created_at.isoformat(),
                                m.content or "",
                                len(m.attachments),
                                ref,
                                f"https://discord.com/channels/{guild.id}/{ch.id}/{m.id}",
                            )
                        )
                        last_id, n = m.id, n + 1
                        if len(batch) >= 500:
                            db.executemany(
                                "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                batch,
                            )
                            batch.clear()
                except (discord.Forbidden, discord.NotFound):
                    pass
                if batch:
                    db.executemany(
                        "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", batch
                    )
                db.execute(
                    "INSERT INTO channels VALUES (?,?,?,?) ON CONFLICT(channel_id) DO UPDATE "
                    "SET name=excluded.name, last_id=excluded.last_id",
                    (ch.id, guild.id, ch.name, last_id),
                )
                db.commit()
                total += n
                if n:
                    print(f"  {guild.name} #{ch.name}: +{n}")
            print(f"{guild.name}: {total} new message(s)")
    finally:
        await client.close()
        db.close()


def search(args: argparse.Namespace) -> None:
    db = connect(args.db)
    sql = [
        "SELECT m.created_utc, m.guild, m.channel, m.author, m.content, m.link "
        "FROM messages_fts f JOIN messages m ON m.id = f.rowid WHERE messages_fts MATCH ?"
    ]
    params: list = [args.query]
    for col, val in (
        ("m.channel", args.channel),
        ("m.author", args.author),
        ("m.guild", args.guild),
    ):
        if val:
            sql.append(f"AND {col} LIKE ?")
            params.append(f"%{val}%")
    if args.since:
        sql.append("AND m.created_utc >= ?")
        params.append(args.since)
    if args.until:
        sql.append("AND m.created_utc < ?")
        params.append(args.until)
    sql.append("ORDER BY m.created_utc LIMIT ?")
    params.append(args.limit)
    for when, guild, chan, who, text, link in db.execute(" ".join(sql), params):
        print(f"{when[:16]}  {guild} #{chan}  {who}: {text[:300]}\n    {link}")


def stats(args: argparse.Namespace) -> None:
    db = connect(args.db)
    for guild, n, first, last in db.execute(
        "SELECT guild, COUNT(*), MIN(created_utc), MAX(created_utc) FROM messages GROUP BY guild"
    ):
        print(f"{guild}: {n} messages, {first[:10]} to {last[:10]}")


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--guild", default="", help="part of a server name; default every server")
    q = sub.add_parser("search")
    q.add_argument("query", help="FTS5 query, e.g. 'arcane OR jinx', '\"exact phrase\"', 'paint*'")
    for flag in ("--channel", "--author", "--guild", "--since", "--until"):
        q.add_argument(flag, default="")
    q.add_argument("--limit", type=int, default=30)
    t = sub.add_parser("stats")
    for sp in (s, q, t):
        sp.add_argument("--db", required=True)
        sp.add_argument("--env", default=".env")
    args = p.parse_args()
    if args.cmd == "sync":
        asyncio.run(sync(args))
    elif args.cmd == "search":
        search(args)
    else:
        stats(args)


if __name__ == "__main__":
    main()
