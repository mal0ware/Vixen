"""Review round 9: gated servers in blueprints, honest undo flags, fresh roles in one plan."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER


def gated_snap(**kw):
    snap = tb.snapshot(**kw)
    snap["roles"]["1"]["perms"] = []
    return snap


def test_gated_server_existing_channel_seen_through_role_perms_is_called_out():
    member = {
        "name": "Member",
        "position": 1,
        "color": "#000000",
        "hoist": False,
        "mentionable": False,
        "managed": False,
        "perms": ["read_messages"],
    }
    staff = dict(member, name="Staff", position=2, perms=[])
    snap = gated_snap(roles={"2": member, "3": staff}, channels={"11": tb.ch("staff")})
    notes = bp.compile_plan(
        bp.parse("name: x\nchannels: [{name: staff, private_to: [Staff]}]"), snap
    ).notes
    assert any("also visible to @Member" in n for n in notes)
    notes = bp.compile_plan(
        bp.parse("name: x\nchannels: [{name: staff, hidden_from: [Member]}]"), snap
    ).notes
    assert any("VISIBLE to @Member" in n for n in notes)


def test_gated_export_says_roles_see_through_their_own_permissions():
    assert "hides channels from @everyone server-wide" in bp.export(gated_snap())


async def test_hidden_from_in_an_existing_category_on_a_gated_server_is_not_refused(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.default_role.permissions = discord.Permissions(send_messages=True)  # gated
    cat = t.FakeChannel("Info", 50)
    g.categories = [cat]
    g.channels.append(cat)
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m,
        {
            "reply": "bp",
            "actions": [],
            "guild": "Mal's server",
            "blueprint": "name: x\ncategories: [{name: Info, hidden_from: [Member], "
            "channels: [{name: newbie-free}]}]",
        },
    )
    assert isinstance(m.replies[-1][1].get("view"), cb.ApproveView), m.replies[-1][0]


async def test_plan_flags_a_step_undo_will_refuse(tmp_path):
    cog = t.make_cog(tmp_path)
    a = await cog.pin(
        cog.bot.guilds[0],
        {
            "op": "set_channel_permissions",
            "channel": "general",
            "target": "@everyone",
            "deny": ["view_channel"],
        },
    )
    assert "undo can't reverse this" in cog.describe(a)
    b = await cog.pin(
        cog.bot.guilds[0],
        {
            "op": "set_channel_permissions",
            "channel": "general",
            "target": "Member",
            "deny": ["attach_files"],
        },
    )
    assert "undo can't" not in cog.describe(b)


async def test_undo_preview_and_undo_agree_on_a_public_channel(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.default_role.permissions = discord.Permissions(view_channel=True)  # not gated
    await tu.applied(
        cog,
        [
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "Member",
                "deny": ["view_channel"],
            }
        ],
    )
    line = cog.describe(cog.undo_plan(MANAGED).actions[0])
    assert "will be refused" not in line  # a public channel: undoing a role's hide is fine
    _, out = await tu.undo(cog)
    assert out[0].startswith("1. ok")


async def test_a_role_made_earlier_in_the_plan_is_found_before_discord_caches_it(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me

    async def create_role(**kw):
        return t.FakeRole(kw["name"], 1)  # like discord.py: not added to g.roles yet

    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)
        c = t.FakeChannel(name, 777)
        return c

    g.create_role, g.create_text_channel = create_role, create_text_channel
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m,
        {
            "reply": "bp",
            "actions": [],
            "guild": "Mal's server",
            "blueprint": "name: x\nroles: [{name: Staff}]\n"
            "channels: [{name: staff-room, private_to: [Staff]}]",
        },
    )
    out = await cog.apply(m.replies[-1][1]["view"].pending)
    assert all(x.startswith(f"{i}. ok") for i, x in enumerate(out, 1)), out
    assert any(getattr(k, "name", "") == "Staff" for k in made["overwrites"])


async def test_undo_skips_restoring_overwrites_on_channels_it_deletes(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    tu.wire_creation(g)
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m,
        {
            "reply": "bp",
            "actions": [],
            "guild": "Mal's server",
            "blueprint": "name: x\nchannels: [{name: lab, hidden_from: [Member]}]",
        },
    )
    await cog.apply(m.replies[-1][1]["view"].pending)
    ops = [a["op"] for a in cog.undo_plan(MANAGED).actions]
    assert ops == ["delete_created"]
