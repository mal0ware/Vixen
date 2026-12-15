"""Load your own messages from Discord's "Request all of my data" package into the index.

    python scripts/discord_export_load.py --db PATH --export package.zip|folder
                                          [--author-name NAME] [--embed] [--dry-run]

The package is read where it is: a .zip is read member by member without
extracting it, and an extracted folder works the same way. Messages go into the
same SQLite database and schema that scripts/discord_index.py builds (the schema
comes from its connect(), so the full-text trigger is identical), which means
`discord_index.py search` and `discord_semantic.py search` find them too.

Rows are written with INSERT OR IGNORE on the message ID, so a rerun adds
nothing, and a message the bot indexer already stored is left as it was. Each
real run is recorded in an `imports` table. --dry-run reads the package and
prints the counts without writing anything.

--embed runs discord_semantic's embed step afterwards. That loads a CPU model
and can run for a long time on a big package, so wrap heavy runs as

    gpuq cpu -- python scripts/discord_export_load.py --db PATH --export ... --embed

Package format. Checked on 2026-12-15 against Discord's help article "Your
Discord Data Package" (support.discord.com/hc/en-us/articles/360004957991) and
the MIT parser purarue/discord_data (discord_data/parse.py):

  verified  Messages has one folder per channel, named by channel ID, plus a
            JSON file mapping channel ID to channel name (index.json in the
            parser). Each folder holds a JSON file about the channel
            (channel.json: "id", and for servers a "guild" object with "id" and
            "name"; recipients for DMs) and the transcript, whose per-message
            fields are "ID", "Timestamp", "Contents", "Attachments" (CDN links).
  verified  Older packages used messages.csv with the columns
            ID,Timestamp,Contents,Attachments in that order; newer ones use
            messages.json, a list of objects with those keys.
  verified  Account info is in account/user.json or Account/user.json with "id".
  verified  Timestamps look like "2021-03-04 05:06:07.123000+00:00" or without
            the fraction (the parser's formats); some newer packages omit the
            offset, and those are taken as UTC.
  assumed   The "c" prefix on folder names (c<channel_id>), the top-level casing
            "Messages"/"Servers"/"Account" in newer packages, "type" values
            ("DM", "GROUP_DM", "GUILD_TEXT", or the API's integers 1, 3, 0), the
            index display names ("Direct Message with name#0", "None" or null),
            Servers/index.json mapping guild ID to name, and Attachments being
            one space-separated string. These come from community scripts and
            tools, not from Discord's documentation, so all of them are optional
            here: either casing, either folder name, a list or a string.

Keep the database out of git: it holds other people's names.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sqlite3
import sys
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from discord_index import connect

IMPORTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS imports (
    id        INTEGER PRIMARY KEY,
    path      TEXT,
    loaded_at TEXT,
    channels  INTEGER,
    messages  INTEGER,
    new_rows  INTEGER,
    skipped   INTEGER
);
"""

INSERT_MESSAGE = "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"

# <root>messages/<c?id>/<file>, matched on the lower-cased path.
CHANNEL_FILE = re.compile(
    r"^((?:[^/]+/)*?)messages/c?(\d+)/(channel\.json|messages\.json|messages\.csv)$"
)

DM_TYPES = {"DM", "1"}
GROUP_DM_TYPES = {"GROUP_DM", "3"}


class Package:
    """Read-only view of an export, zipped or extracted, with case-insensitive paths."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.zip: zipfile.ZipFile | None = None
        if path.is_dir():
            names = [p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file()]
        elif zipfile.is_zipfile(path):
            self.zip = zipfile.ZipFile(path)
            names = [n for n in self.zip.namelist() if not n.endswith("/")]
        else:
            raise FileNotFoundError(f"not a folder or a zip file: {path}")
        self.names = {n.lower(): n for n in names}

    def close(self) -> None:
        if self.zip:
            self.zip.close()

    def has(self, lower: str) -> bool:
        return lower in self.names

    def open_text(self, lower: str) -> io.TextIOBase:
        real = self.names[lower]
        if self.zip:
            raw = self.zip.open(real)
            return io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        return open(self.path / real, encoding="utf-8-sig", newline="")

    def read_json(self, lower: str) -> Any:
        """The parsed file, or None if it is missing or not valid JSON."""
        if lower not in self.names:
            return None
        try:
            with self.open_text(lower) as f:
                return json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError, zipfile.BadZipFile, zlib.error):
            return None


@dataclass
class Channel:
    channel_id: int
    guild_id: int
    guild: str
    name: str


@dataclass
class Loaded:
    author_id: int | None
    author: str
    channels: list[Channel] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)


def parse_time(value: Any) -> str | None:
    """ISO 8601 in UTC with +00:00, like the indexer's created_at.isoformat()."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().strip('"')
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def count_attachments(value: Any) -> int:
    if isinstance(value, list):
        return sum(1 for v in value if v)
    if isinstance(value, str):
        return len(value.split())
    return 0


def dm_name(display: Any, channel_id: int) -> str:
    if isinstance(display, str) and display not in ("", "None"):
        m = re.match(r"^Direct Message with (.+?)(?:#0)?$", display)
        return f"DM with {m.group(1)}" if m else display
    return f"DM {channel_id}"


def describe_channel(info: dict, channel_id: int, display: Any, servers: dict[str, Any]) -> Channel:
    kind = str(info.get("type", "")).upper()
    guild = info.get("guild")
    if isinstance(guild, dict) and str(guild.get("id", "")).isdigit():
        gid = int(guild["id"])
        gname = guild.get("name") or servers.get(str(gid)) or str(gid)
        name = info.get("name") or (display if display not in (None, "None") else None)
        if isinstance(name, str) and " in " in name and not info.get("name"):
            name = name.rsplit(" in ", 1)[0]  # index shows "general in Server"
        return Channel(channel_id, gid, str(gname), str(name or channel_id))
    if kind in GROUP_DM_TYPES:
        name = info.get("name") or (display if display not in (None, "None") else None)
        return Channel(channel_id, 0, "Group DM", str(name or f"Group DM {channel_id}"))
    return Channel(channel_id, 0, "Direct Messages", dm_name(display, channel_id))


def iter_messages(pkg: Package, folder: str, files: set[str]) -> Iterator[Any]:
    """Raw message records from messages.json, or messages.csv if there is no json."""
    if "messages.json" in files:
        data = pkg.read_json(folder + "messages.json")
        if isinstance(data, dict):
            data = data.get("messages", [])
        if not isinstance(data, list):
            yield None  # unreadable file counts as one skipped record
            return
        yield from data
    elif "messages.csv" in files:
        try:
            with pkg.open_text(folder + "messages.csv") as f:
                yield from csv.DictReader(f)
        except (UnicodeDecodeError, csv.Error, OSError, zipfile.BadZipFile, zlib.error):
            yield None


def to_row(rec: Any, author_id: int | None, author: str, ch: Channel) -> tuple | None:
    if not isinstance(rec, dict):
        return None
    mid = str(rec.get("ID") or "").strip()
    when = parse_time(rec.get("Timestamp"))
    if not mid.isdigit() or when is None:
        return None
    content = rec.get("Contents")
    content = content if isinstance(content, str) else ""
    where = ch.guild_id or "@me"
    return (
        int(mid),
        ch.guild_id,
        ch.guild,
        ch.channel_id,
        ch.name,
        author_id,
        author,
        when,
        content,
        count_attachments(rec.get("Attachments")),
        None,
        f"https://discord.com/channels/{where}/{ch.channel_id}/{mid}",
    )


def load_export(path: Path, author_name: str | None = None) -> Loaded:
    pkg = Package(path)
    try:
        found: dict[str, dict[str, set[str]]] = {}
        folder_of: dict[tuple[str, str], str] = {}
        for lower in pkg.names:
            m = CHANNEL_FILE.match(lower)
            if m:
                root, cid, fname = m.groups()
                found.setdefault(root, {}).setdefault(cid, set()).add(fname)
                folder_of[(root, cid)] = lower[: -len(fname)]
        root = min(found, key=lambda r: (r.count("/"), r)) if found else ""

        user = pkg.read_json(root + "account/user.json")
        user = user if isinstance(user, dict) else {}
        uid = str(user.get("id", ""))
        author_id = int(uid) if uid.isdigit() else None
        name = author_name or user.get("username") or "me"
        disc = str(user.get("discriminator", "0"))
        if not author_name and user.get("username") and disc not in ("0", "", "None"):
            name = f"{name}#{disc}"
        out = Loaded(author_id, str(name))
        if author_id is None:
            out.warnings.append("no readable account/user.json; author_id left empty")
        if not found:
            out.warnings.append("no messages/<channel_id>/ folders found in the package")
            return out

        index = pkg.read_json(root + "messages/index.json")
        index = index if isinstance(index, dict) else {}
        servers = pkg.read_json(root + "servers/index.json")
        servers = servers if isinstance(servers, dict) else {}

        for cid, files in sorted(found[root].items()):
            folder = folder_of[(root, cid)]
            info = pkg.read_json(folder + "channel.json")
            info = info if isinstance(info, dict) else {}
            ch = describe_channel(info, int(cid), index.get(cid), servers)
            out.channels.append(ch)
            for rec in iter_messages(pkg, folder, files):
                row = to_row(rec, out.author_id, out.author, ch)
                if row is None:
                    out.skipped += 1
                else:
                    out.rows.append(row)
        return out
    finally:
        pkg.close()


def existing_ids(db_path: Path, ids: list[int]) -> set[int]:
    """IDs already in the database, read-only; empty if there is no database yet."""
    if not db_path.exists():
        return set()
    db = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
            return set()
        have: set[int] = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            have.update(
                r[0] for r in db.execute(f"SELECT id FROM messages WHERE id IN ({marks})", chunk)
            )
        return have
    finally:
        db.close()


def write(db_path: Path, export: Path, data: Loaded) -> int:
    db = connect(str(db_path))
    try:
        db.executescript(IMPORTS_SCHEMA)
        before = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        for i in range(0, len(data.rows), 1000):
            db.executemany(INSERT_MESSAGE, data.rows[i : i + 1000])
        # last_id stays NULL so the bot indexer's sync still fetches the full history
        # of these channels; a row it already has is left alone.
        db.executemany(
            "INSERT OR IGNORE INTO channels VALUES (?,?,?,NULL)",
            [(c.channel_id, c.guild_id, c.name) for c in data.channels],
        )
        new = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] - before
        db.execute(
            "INSERT INTO imports (path, loaded_at, channels, messages, new_rows, skipped) "
            "VALUES (?,?,?,?,?,?)",
            (
                str(export.resolve()),
                datetime.now(UTC).isoformat(),
                len(data.channels),
                len(data.rows),
                new,
                data.skipped,
            ),
        )
        db.commit()
        return new
    finally:
        db.close()


def run_embed(db_path: Path) -> None:
    import discord_semantic  # lazy: needs fastembed, which tests and dry runs do not

    discord_semantic.embed(argparse.Namespace(db=str(db_path), threads=4, batch=256))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--db", required=True, help="SQLite database (created if missing)")
    p.add_argument("--export", required=True, help="the package .zip or its extracted folder")
    p.add_argument("--author-name", default=None, help="name to store as the author")
    p.add_argument("--embed", action="store_true", help="run semantic embedding afterwards")
    p.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    args = p.parse_args(argv)

    export, db_path = Path(args.export), Path(args.db)
    if not export.exists():
        print(f"error: {export} does not exist", file=sys.stderr)
        return 2
    try:
        data = load_export(export, args.author_name)
    except (FileNotFoundError, zipfile.BadZipFile, zlib.error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    for w in data.warnings:
        print(f"warning: {w}", file=sys.stderr)

    if args.dry_run:
        have = existing_ids(db_path, [r[0] for r in data.rows])
        new = len({r[0] for r in data.rows} - have)
    else:
        new = write(db_path, export, data)
    print(
        f"{'dry run: ' if args.dry_run else ''}{len(data.channels)} channel(s), "
        f"{len(data.rows)} message(s), {new} new row(s), "
        f"{len(data.rows) - new} already indexed, {data.skipped} skipped (malformed)"
    )
    if args.embed and not args.dry_run:
        run_embed(db_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
