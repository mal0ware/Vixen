"""Review round 19: a role with extra denies isn't left seeing a private copy."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
STAFF = {
    "name": "Staff",
    "position": 2,
    "color": "#000000",
    "hoist": False,
    "mentionable": False,
    "managed": False,
    "perms": ["send_messages"],
}
MODLOG = {
    "role:1": {"allow": [], "deny": ["read_messages"]},
    "role:2": {"allow": ["read_messages"], "deny": ["send_messages"]},
}


def test_private_channel_role_with_other_denies_is_left_out():
    snap = tb.snapshot(roles={"2": STAFF}, channels={"11": tb.ch("mod-log", overwrites=MODLOG)})
    text = bp.export(snap)
    ch = bp.parse(text).channels[0]
    # Staff still sees it, and its Send deny comes along: the same as the source.
    assert ch.private and ch.private_to == ["Staff"]
    assert ch.deny_roles == {"Staff": ["send_messages"]}
    steps = bp.compile_plan(bp.parse(text), tb.snapshot(roles=snap["roles"])).actions
    assert {
        "op": "set_channel_permissions",
        "channel": "mod-log",
        "ref_step": 1,
        "target": "Staff",
        "deny": ["send_messages"],
    } in steps


def test_same_for_a_category():
    snap = tb.snapshot(
        roles={"2": STAFF},
        channels={
            "10": tb.ch("Logs", "category", overwrites=MODLOG),
            "11": tb.ch("a", category="10", overwrites=MODLOG),
        },
    )
    b = bp.parse(bp.export(snap))
    assert b.categories[0].private_to == ["Staff"]
    assert b.categories[0].deny_roles == {"Staff": ["send_messages"]}


async def test_vixen_keeps_view_on_channels_it_makes_with_own_permissions(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    cat = t.FakeChannel("Hidden", 50)
    cat.overwrites = {
        g.default_role: discord.PermissionOverwrite(view_channel=False),
        me: discord.PermissionOverwrite(view_channel=True),
    }
    g.categories = [cat]
    g.channels.append(cat)
    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)

    g.create_text_channel = create_text_channel
    await t.run(
        cog,
        [{"op": "create_text_channel", "name": "x", "category": "Hidden", "own_permissions": True}],
    )
    assert made["overwrites"][me].view_channel is True
    assert made["overwrites"][g.default_role].view_channel is False
