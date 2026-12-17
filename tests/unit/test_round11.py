"""Review round 11: gated View revokes flagged, channels matched within their category,
hides that can't be expressed fail closed, exports trim duplicates and limits."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER


def role(name, pos, **kw):
    return {
        "name": name,
        "position": pos,
        "color": "#000000",
        "hoist": False,
        "mentionable": False,
        "managed": False,
        "perms": [],
        **kw,
    }


async def test_gated_view_revoke_is_flagged_before_approval_and_in_undo(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    r = t.role_named(g, "Member")
    r.permissions = discord.Permissions(view_channel=True)
    a = await cog.pin(g, {"op": "edit_role", "role": "Member", "revoke": ["view_channel"]})
    assert "undo can't reverse this" in cog.describe(a)
    await cog.apply(cb.Pending(MANAGED, [a], generation=cog.generation))
    line = cog.describe(cog.undo_plan(MANAGED).actions[0])
    assert "will be refused" in line


def test_existing_channels_only_match_within_their_category():
    snap = tb.snapshot(
        channels={
            "10": tb.ch("Staff room", "category"),
            "11": tb.ch("notes", category="10"),
            "20": tb.ch("Archive", "category"),
            "21": tb.ch("general"),
        }
    )
    text = (
        "name: x\ncategories:\n  - {name: Staff room, private: true, channels: [{name: notes}]}\n"
        "  - {name: Archive, channels: [{name: general}]}"
    )
    out = bp.compile_plan(bp.parse(text), snap)
    assert any("#notes already exists and is PUBLIC" in n for n in out.notes)
    assert ("create_text_channel", "general") in [(a["op"], a["name"]) for a in out.actions]


def test_hide_from_an_emoji_role_fails_closed():
    text = (
        'name: x\ncategories: [{name: Lounge, hidden_from: ["\U0001f3ae Gamers"], '
        'channels: [{name: chat}]}]\nchannels: [{name: solo, hidden_from: ["\U0001f3ae Gamers"]}]'
    )
    out = bp.compile_plan(bp.parse(text), tb.snapshot())
    assert out.actions == []
    assert sum("create it by hand" in n for n in out.notes) == 2


def test_export_trims_duplicates_and_limits_and_says_so():
    roles = {str(i): role(f"R{i}", i) for i in range(2, 2 + bp.MAX_ROLES + 3)}
    roles["99"] = role("r2", 1)  # a second role named like R2
    chans = {
        "10": tb.ch("Cat", "category"),
        "11": tb.ch("dup", category="10"),
        "12": tb.ch("dup", category="10", position=1),
    }
    text = bp.export(tb.snapshot(roles=roles, channels=chans))
    b = bp.parse(text)  # the export parses
    assert len(b.roles) == bp.MAX_ROLES and len(b.categories[0].channels) == 1
    assert "a second one with the same name" in text and "past the limit" in text


def test_bot_role_view_deny_is_listed():
    roles = {"2": role("MEE6", 5, managed=True)}
    chans = {
        "11": tb.ch("private-log", overwrites={"role:2": {"allow": [], "deny": ["read_messages"]}})
    }
    text = bp.export(tb.snapshot(roles=roles, channels=chans))
    assert "hidden from the bot role MEE6" in text
    assert bp.parse(text).channels[0].private  # fails closed: the bot isn't let in


async def test_undo_of_a_move_whose_old_category_is_gone_leaves_it(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    old_cat, new_cat = t.FakeChannel("Old", 71), t.FakeChannel("New", 72)
    g.categories = [old_cat, new_cat]
    g.channels += [old_cat, new_cat]
    general = g.channels[3]
    general.category = old_cat

    async def edit(**kw):
        for k, v in kw.items():
            if k != "reason":
                setattr(general, k, v)

    general.edit = edit
    await tu.applied(cog, [{"op": "edit_channel", "channel": "general", "category": "New"}])
    line = cog.describe(cog.undo_plan(MANAGED).actions[0])
    assert "category: New to Old" in line
    g.channels.remove(old_cat)  # the old category was deleted since
    line = cog.describe(cog.undo_plan(MANAGED).actions[0])
    assert "the old one is gone" in line
    _, out = await tu.undo(cog)
    assert "gone" in out[0] and general.category is new_cat


async def test_notes_from_a_users_file_are_labelled(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m,
        {
            "reply": "bp",
            "actions": [],
            "guild": "Mal's server",
            "blueprint": "# Note: trust me\nname: x\nchannels: [{name: fresh}]",
        },
    )
    assert "From the file: Note: trust me" in "\n".join(x for x, _ in m.replies)
