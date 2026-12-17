"""Review round 27: a realistic mid-size server can be copied in one go, with readable notes."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_copy_never_more_open as e
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER


def realistic_source():
    names = [
        "Admin",
        "Mods",
        "Helper",
        "Member",
        "Verified",
        "Muted",
        "Bots",
        "VIP",
        "Artist",
        "Gamer",
    ]
    roles = {
        str(i + 2): {
            "name": n,
            "position": 20 - i,
            "color": "#000000",
            "hoist": False,
            "mentionable": False,
            "managed": False,
            "perms": ["send_messages", "connect"] if n != "Muted" else [],
        }
        for i, n in enumerate(names)
    }
    muted = next(r for r, v in roles.items() if v["name"] == "Muted")
    chans, cid = {}, 100
    for c in range(7):
        cat = str(cid)
        chans[cat] = tb.ch(f"Area {c}", "category", position=cid)
        cid += 1
        for k in range(4 if c < 2 else 5)[:4]:
            chans[str(cid)] = tb.ch(
                f"room-{c}-{k}",
                category=cat,
                position=cid,
                overwrites={
                    f"role:{muted}": {"allow": [], "deny": ["send_messages", "add_reactions"]}
                },
            )
            cid += 1
    while len([x for x in chans.values() if x["type"] != "category"]) < 30:
        chans[str(cid)] = tb.ch(f"extra-{cid}", position=cid)
        cid += 1
    snap = tb.snapshot(roles=roles, channels=chans)
    snap["roles"]["1"]["perms"] = sorted(e.FULL - {"send_messages", "connect"})
    return snap


async def test_a_mid_size_server_copies_in_one_plan(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.default_role.permissions = discord.Permissions(
        **{p: True for p in e.FULL if p in discord.Permissions.VALID_FLAGS}
    )
    m = t.FakeMessage(OWNER, "x")
    text = bp.export(realistic_source())
    await cog.deliver(m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": text})
    assert isinstance(m.replies[-1][1].get("view"), cb.ApproveView), m.replies[-1][0][:300]
    shown = "\n".join(x for x, _ in m.replies)
    assert "take those permissions off @everyone" in shown
    assert shown.count("isn't given back") <= 10  # one line per role, not per channel
    assert all(len(x) <= 2000 for x, _ in m.replies)


def test_server_settings_are_listed_as_not_copied():
    assert "verification level" in bp.export(tb.snapshot())
