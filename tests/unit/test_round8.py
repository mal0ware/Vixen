"""Review round 8: privacy holds in every corner of blueprints and undo."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER


def role(name, pos):
    return {
        "name": name,
        "position": pos,
        "color": "#000000",
        "hoist": False,
        "mentionable": False,
        "managed": False,
        "perms": [],
    }


def test_private_channel_in_an_existing_open_category_gets_its_own_permissions():
    snap = tb.snapshot(
        roles={"2": role("Staff", 2), "3": role("Guests", 1)},
        channels={
            "10": tb.ch(
                "Lobby", "category", overwrites={"role:3": {"allow": ["read_messages"], "deny": []}}
            )
        },
    )
    text = "name: x\ncategories: [{name: Lobby, channels: [{name: s, private_to: [Staff]}]}]"
    (step,) = bp.compile_plan(bp.parse(text), snap).actions
    assert step["own_permissions"] is True and step["private_to_roles"] == ["Staff"]


async def test_private_step_never_keeps_a_copied_view_allow(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    cat = t.FakeChannel("Lobby", 50)
    guests = t.role_named(g, "Member")
    cat.overwrites = {guests: discord.PermissionOverwrite(view_channel=True, send_messages=True)}
    g.categories = [cat]
    g.channels.append(cat)
    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)

    g.create_text_channel = create_text_channel
    out = await t.run(
        cog, [{"op": "create_text_channel", "name": "s", "category": "Lobby", "private": True}]
    )
    assert out[0].startswith("1. ok")
    copied = made["overwrites"][guests]
    assert copied.view_channel is None and copied.send_messages is True


def test_own_permissions_is_for_blueprints_only():
    a = {"op": "create_text_channel", "name": "x", "own_permissions": True}
    assert "doesn't take own_permissions" in cb.plan_problem([a])
    assert cb.plan_problem([a], blueprint=True) is None


async def test_own_permissions_keeps_the_categorys_denies(tmp_path):
    """A Muted Send deny and @everyone's View deny on the category stay on the new channel."""
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    muted = t.role_named(g, "Member")
    cat = t.FakeChannel("Vault", 50)
    cat.overwrites = {
        g.default_role: discord.PermissionOverwrite(view_channel=False),
        muted: discord.PermissionOverwrite(send_messages=False),
    }
    g.categories = [cat]
    g.channels.append(cat)
    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)

    g.create_text_channel = create_text_channel
    out = await t.run(
        cog,
        [{"op": "create_text_channel", "name": "x", "category": "Vault", "own_permissions": True}],
    )
    assert out[0].startswith("1. ok")
    assert made["overwrites"][g.default_role].view_channel is False
    assert made["overwrites"][muted].send_messages is False


async def test_own_permissions_preview_says_what_happens(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    cat = t.FakeChannel("Lobby", 50)
    g.categories = [cat]
    g.channels.append(cat)
    a = await cog.pin(
        g,
        {
            "op": "create_text_channel",
            "name": "x",
            "category": "Lobby",
            "private": True,
            "own_permissions": True,
        },
    )
    assert "keeps every deny from Lobby but none of its View allows; private as listed" in (
        cog.describe(a)
    )


async def test_undo_will_not_make_a_channel_public_again(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    general = g.channels[3]
    await tu.applied(
        cog,
        [
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "@everyone",
                "deny": ["view_channel"],
            }
        ],
    )
    line = cog.describe(cog.undo_plan(MANAGED).actions[0])
    assert "will be refused" in line
    _, out = await tu.undo(cog)
    assert "FAILED" in out[0] and "more people see" in out[0]
    assert general.overwrites[g.default_role].view_channel is False


def test_copy_from_and_yaml_show_what_export_left_out():
    snap = tb.snapshot(
        channels={
            "11": tb.ch("x", overwrites={"member:9": {"allow": [], "deny": ["read_messages"]}})
        }
    )
    text = bp.export(snap)
    lines = [
        ln.lstrip("# ").strip()
        for ln in text.splitlines()
        if ln.startswith(("# Left out:", "# Not covered"))
    ]
    assert any("one member" in ln for ln in lines) and any("slowmode" in ln for ln in lines)


async def test_left_out_lines_reach_the_plan_notes(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x")
    text = "# Left out: #x: a permission set for one member\nname: x\nchannels: [{name: fresh}]"
    await cog.deliver(m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": text})
    assert "a permission set for one member" in "\n".join(x for x, _ in m.replies)


def test_existing_channels_visible_to_hidden_roles_are_called_out():
    snap = tb.snapshot(
        roles={"2": role("Newbies", 1), "3": role("Staff", 2), "4": role("Members", 3)},
        channels={
            "11": tb.ch("lab"),
            "12": tb.ch(
                "staff",
                overwrites={
                    "role:1": {"allow": [], "deny": ["read_messages"]},
                    "role:3": {"allow": ["read_messages"], "deny": []},
                    "role:4": {"allow": ["read_messages"], "deny": []},
                },
            ),
        },
    )
    text = (
        "name: x\nchannels: [{name: lab, hidden_from: [Newbies]}, "
        "{name: staff, private_to: [Staff]}]"
    )
    notes = bp.compile_plan(bp.parse(text), snap).notes
    assert any("VISIBLE to @Newbies" in n for n in notes)
    assert any("also visible to @Members" in n for n in notes)


def test_voice_send_denies_are_listed_as_left_out():
    snap = tb.snapshot(
        channels={
            "13": tb.ch(
                "talk", "voice", overwrites={"role:1": {"allow": [], "deny": ["send_messages"]}}
            )
        }
    )
    assert bp.parse(bp.export(snap)).channels[0].deny_everyone == ["send_messages"]


async def test_status_on_a_full_length_plan_goes_in_a_followup(tmp_path):
    cog = t.make_cog(tmp_path)
    view = cb.ApproveView(cog, cb.Pending(MANAGED, [], generation=cog.generation))
    i = t.fake_interaction(OWNER)
    i.message.content = "x" * 1995
    await view.cancel.callback(i)
    assert i.response.sent[0] == ("edit", {"view": None})
    assert i.followup.sent[-1][1] == "Cancelled."


def test_failed_count_ignores_channel_names():
    assert cb.re.match(r"^\d+\. FAILED ", "1. ok: create_category (name=FAILED-ideas)") is None
