"""Post embeds and set up the colour picker over REST, without running the bot.

    python scripts/vixen_rest.py embed-post NAME --guild "MΛL" --channel welcome [--edit MSG_ID]
    python scripts/vixen_rest.py colors-setup --guild "MΛL" --channel roles-and-access
        [--edit MSG_ID]
    python scripts/vixen_rest.py check-designs

Uses DISCORD_TOKEN from .env and never prints it. No gateway connection, so a
Vixen process running elsewhere is not disturbed. The colour picker's buttons
only answer while the bot itself is running (cogs/roles.py handles them).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from find_owner_photos import load_token  # noqa: E402

from vixen.services import color_roles as cr  # noqa: E402
from vixen.services.embeds import design_names, load_design, to_payload  # noqa: E402

EMBED_DIR = ROOT / "data" / "embeds"
Route = discord.http.Route


async def find_guild(client: discord.Client, name: str) -> discord.Guild:
    guilds = [g async for g in client.fetch_guilds(limit=None)]
    match = [g for g in guilds if name.lower() in g.name.lower()]
    if len(match) != 1:
        sys.exit(f"Expected one server matching {name!r}; found {[g.name for g in match]}")
    return match[0]


async def find_channel(http, guild_id: int, name: str) -> dict:
    for d in await http.get_all_guild_channels(guild_id):
        if d["name"] == name.lstrip("#") and d["type"] in (0, 5):
            return d
    sys.exit(f"No text channel #{name}")


async def send_or_edit(http, channel_id, payload: dict, edit: str | None) -> str:
    if edit:
        route = Route("PATCH", "/channels/{c}/messages/{m}", c=channel_id, m=edit)
    else:
        route = Route("POST", "/channels/{c}/messages", c=channel_id)
    msg = await http.request(route, json=payload)
    return msg["id"]


async def embed_post(client, args) -> None:
    design = load_design(EMBED_DIR / f"{args.name}.json")
    guild = await find_guild(client, args.guild)
    ch = await find_channel(client.http, guild.id, args.channel)
    payload = {"content": "", "embeds": [to_payload(design)]}
    mid = await send_or_edit(client.http, ch["id"], payload, args.edit)
    print(f"embed {args.name} -> #{ch['name']} message {mid}")


async def colors_setup(client, args) -> None:
    http = client.http
    guild = await find_guild(client, args.guild)
    roles = {r["name"]: r for r in await http.get_roles(guild.id)}
    picked: list[tuple[int, str]] = []
    for c in cr.PALETTE:
        r = roles.get(c.name)
        if r is None:
            r = await http.create_role(
                guild.id, reason="Colour picker setup", name=c.name, color=c.value
            )
            print(f"created role {c.name}")
        picked.append((int(r["id"]), c.label))
    # Colour roles sit just above Contributor and Member, so their colour shows
    # for ordinary members while staff colours still win for staff.
    all_roles = await http.get_roles(guild.id)
    base = max(
        (r["position"] for r in all_roles if r["name"] in ("Contributor", "Member")), default=0
    )
    colour_ids = [str(rid) for rid, _ in picked]
    # Only the colour roles are moved; Discord shifts the rest to make room.
    order = [{"id": rid, "position": base + 1 + i} for i, rid in enumerate(reversed(colour_ids))]
    try:
        await http.request(
            Route("PATCH", "/guilds/{g}/roles", g=guild.id),
            json=order,
            reason="Colour picker setup",
        )
    except discord.HTTPException as e:
        print(f"role ordering skipped: {e}")
    embed = {
        "type": "rich",
        "title": "Name colour",
        "description": "Pick a colour for your name. Pick it again, or press Clear colour, "
        "to remove it.\n\n" + cr.swatch_lines(picked),
        "color": 0x58A6FF,
        "footer": {"text": "One colour at a time. Buttons work while Vixen is online."},
    }
    ch = await find_channel(http, guild.id, args.channel)
    payload = {
        "embeds": [embed],
        "components": cr.button_rows(picked),
        "allowed_mentions": {"parse": []},
    }
    mid = await send_or_edit(http, ch["id"], payload, args.edit)
    print(f"colour picker -> #{ch['name']} message {mid}")


def check_designs(_args) -> None:
    bad = 0
    for name in design_names(EMBED_DIR):
        try:
            load_design(EMBED_DIR / f"{name}.json")
            print(f"ok    {name}")
        except Exception as e:
            bad += 1
            print(f"FAIL  {name}: {e}")
    sys.exit(1 if bad else 0)


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("embed-post")
    e.add_argument("name")
    c = sub.add_parser("colors-setup")
    for sp in (e, c):
        sp.add_argument("--guild", required=True)
        sp.add_argument("--channel", required=True)
        sp.add_argument("--edit", default=None, help="edit this message ID instead of posting")
        sp.add_argument("--env", default=str(ROOT / ".env"))
    sub.add_parser("check-designs")
    args = p.parse_args()
    if args.cmd == "check-designs":
        check_designs(args)
        return

    async def run():
        client = discord.Client(intents=discord.Intents.none())
        await client.login(load_token(Path(args.env)))
        try:
            await (embed_post if args.cmd == "embed-post" else colors_setup)(client, args)
        finally:
            await client.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
