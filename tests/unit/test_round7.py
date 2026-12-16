"""Review round 7: blueprints never end up less private than asked; undo obeys plan rules."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER

STAFF = {
    "name": "Staff",
    "position": 2,
    "color": "#000000",
    "hoist": False,
    "mentionable": False,
    "managed": False,
    "perms": [],
}
MEMBERS = {
    "name": "Members",
    "position": 1,
    "color": "#000000",
    "hoist": False,
    "mentionable": False,
    "managed": False,
    "perms": [],
}


def test_existing_category_open_to_others_does_not_leak_into_new_channels():
    # The server's Secret is hidden from @everyone but open to Members.
    snap = tb.snapshot(
        roles={"2": STAFF, "3": MEMBERS},
        channels={
            "10": tb.ch(
                "Secret",
                "category",
                overwrites={
                    "role:1": {"allow": [], "deny": ["read_messages"]},
                    "role:3": {"allow": ["read_messages"], "deny": []},
                },
            )
        },
    )
    text = (
        "name: x\ncategories: [{name: Secret, private_to: [Staff], channels: [{name: staff-only}]}]"
    )
    out = bp.compile_plan(bp.parse(text), snap)
    (step,) = out.actions
    assert step["own_permissions"] is True and step["private_to_roles"] == ["Staff"]


def test_existing_public_category_with_hidden_from_hides_new_channels():
    snap = tb.snapshot(roles={"2": STAFF}, channels={"10": tb.ch("Info", "category")})
    text = (
        "name: x\ncategories: [{name: Info, hidden_from: [Staff], channels: [{name: newbie-free}]}]"
    )
    out = bp.compile_plan(bp.parse(text), snap)
    assert out.actions[0]["own_permissions"] is True
    assert out.actions[1] == {
        "op": "set_channel_permissions",
        "channel": "newbie-free",
        "target": "Staff",
        "deny": ["view_channel"],
        "ref_step": 1,
    }


def test_existing_public_channel_that_should_be_private_is_called_out():
    snap = tb.snapshot(channels={"11": tb.ch("staff-chat")})
    out = bp.compile_plan(bp.parse("name: x\nchannels: [{name: staff-chat, private: true}]"), snap)
    assert out.actions == [] and any("PUBLIC" in n for n in out.notes)


async def test_own_permissions_ignores_the_category_at_apply(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    cat = t.FakeChannel("Secret", 50)
    member = t.role_named(g, "Member")
    cat.overwrites = {member: discord.PermissionOverwrite(view_channel=True)}
    g.categories = [cat]
    g.channels.append(cat)
    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)

    g.create_text_channel = create_text_channel
    out = await t.run(
        cog,
        [
            {
                "op": "create_text_channel",
                "name": "x",
                "category": "Secret",
                "private": True,
                "own_permissions": True,
            }
        ],
    )
    assert out[0].startswith("1. ok")
    assert made["overwrites"][member].view_channel is None  # the View allow was not copied
    assert made["overwrites"][g.default_role].view_channel is False


def test_export_lists_every_overwrite_it_cannot_express():
    snap = tb.snapshot(
        roles={"2": STAFF},
        channels={
            "11": tb.ch(
                "news",
                overwrites={
                    "role:1": {"allow": [], "deny": ["send_messages", "add_reactions"]},
                    "role:2": {"allow": ["send_messages"], "deny": ["attach_files"]},
                },
            )
        },
    )
    text = bp.export(snap)
    news = bp.parse(text).channels[0]
    assert news.deny_everyone == ["add_reactions"]  # copied, not lost
    assert "#news: Staff allow send_messages (the copy is stricter)" in text
    assert "#news: Staff deny attach_files (can't be copied, so the copy is made private)" in text
    assert news.private  # fails closed
    assert "slowmode" in text
    assert bp.parse(text).channels[0].read_only  # the part it can express is kept


async def test_blueprints_only_run_in_dms(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x", guild=cog.bot.guilds[0])
    await cog.deliver(m, {"reply": "bp", "actions": [], "blueprint": "name: x"})
    assert "in a DM" in m.replies[-1][0] and "view" not in m.replies[-1][1]


async def test_copy_from_builds_the_blueprint_from_the_real_server(tmp_path):
    cog = t.make_cog(tmp_path)
    src, dst = cog.bot.guilds[1], cog.bot.guilds[0]
    src.owner_id = OWNER
    src.member_count = 1
    hidden = t.FakeChannel("vault", 90)
    hidden.overwrites = {src.default_role: discord.PermissionOverwrite(view_channel=False)}
    hidden.type = type("T", (), {"name": "text"})()
    hidden.category, hidden.topic, hidden.position = None, None, 0
    src.channels = [hidden]
    for c in dst.channels:
        c.type = type("T", (), {"name": "text"})()
    m = t.FakeMessage(OWNER, "set up mine like Other place")
    await cog.deliver(
        m, {"reply": "ok", "actions": [], "copy_from": "Other place", "guild": "Mal's server"}
    )
    text = "\n".join(x for x, _ in m.replies).replace("\\", "")
    assert "create_text_channel (name=vault, private=True" in text


async def test_copy_from_a_server_mal_does_not_own_is_refused(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m, {"reply": "ok", "actions": [], "copy_from": "Other place", "guild": "Mal's server"}
    )
    assert "can't copy" in m.replies[-1][0]


# ---------------------------------------------------------------- undo obeys plan rules


async def test_undo_will_not_reopen_a_private_channel(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    general = g.channels[3]
    member = t.role_named(g, "Member")
    general.overwrites[g.default_role] = discord.PermissionOverwrite(view_channel=False)
    general.overwrites[member] = discord.PermissionOverwrite(view_channel=True)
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
    _, out = await tu.undo(cog)
    assert "FAILED" in out[0] and "private" in out[0]
    assert general.overwrites[member].view_channel is False


async def test_undo_will_not_grant_view_on_a_gated_server(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    r = t.role_named(g, "Member")
    r.permissions = discord.Permissions(view_channel=True)
    await tu.applied(cog, [{"op": "edit_role", "role": "Member", "revoke": ["view_channel"]}])
    g.default_role.permissions = discord.Permissions(send_messages=True)  # gated now
    _, out = await tu.undo(cog)
    assert "FAILED" in out[0] and "server-wide" in out[0] and not r.permissions.view_channel


async def test_undo_previews_use_live_names_and_category_wording(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    tu.wire_creation(g)

    async def create_category(name, **kw):
        c = t.FakeChannel(name, 801)
        c.type = type("T", (), {"name": "category"})()
        g.channels.append(c)
        return c

    g.create_category = create_category
    await tu.applied(
        cog, [{"op": "create_category", "name": "Proj"}, {"op": "create_role", "name": "Readers"}]
    )
    t.role_named(g, "Readers").name = "Renamed"
    lines = [cog.describe(a) for a in cog.undo_plan(MANAGED).actions]
    assert any("@Renamed" in x for x in lines)
    assert any("channels in it" in x for x in lines)
