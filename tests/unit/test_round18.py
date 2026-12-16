"""Review round 18: channels in a category never inherit its allows; permission names in
blueprints are checked and normalised."""

import sys

import discord
import pytest

sys.path.insert(0, ".")
import tests.unit.test_claude_refusals as t
import tests.unit.test_round16 as r16
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER


def test_every_channel_in_a_category_states_its_own_permissions():
    out = bp.compile_plan(
        bp.parse("name: x\ncategories: [{name: Info, channels: [{name: rules}]}]"), r16.target()
    )
    ch = next(a for a in out.actions if a.get("name") == "rules")
    assert ch["own_permissions"] is True


def test_own_permissions_keeps_denies_and_drops_allows():
    member, muted = t.FakeRole("Verified", 1), t.FakeRole("Muted", 2)
    ow = cb.strip_copied_allows(
        {
            member: discord.PermissionOverwrite(send_messages=True, view_channel=True),
            muted: discord.PermissionOverwrite(send_messages=False),
        }
    )
    assert ow[member].send_messages is None and ow[member].view_channel is None
    assert ow[muted].send_messages is False


async def test_read_only_rules_stays_read_only_with_an_updated_cache(tmp_path):
    """The gateway has already put 'Verified allow Send' on the category when #rules is made."""
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    verified = t.role_named(g, "Member")
    cat = t.FakeChannel("Info", 50)
    cat.overwrites = {verified: discord.PermissionOverwrite(send_messages=True)}
    g.categories = [cat]
    g.channels.append(cat)
    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)
        c = t.FakeChannel(name, 801)
        c.overwrites = dict(kw.get("overwrites") or {})
        return c

    g.create_text_channel = create_text_channel
    out = await t.run(
        cog,
        [
            {"op": "create_text_channel", "name": "rules", "category": "Info"},
        ],
    )
    assert out[0].startswith("1. ok")
    # A plain plan still copies the category, as Discord does...
    assert made["overwrites"][verified].send_messages is True
    made.clear()
    out = await t.run(
        cog,
        [
            {
                "op": "create_text_channel",
                "name": "rules2",
                "category": "Info",
                "own_permissions": True,
            }
        ],
    )
    # ...but a blueprint channel doesn't inherit the allow.
    assert made["overwrites"][verified].send_messages is None


@pytest.mark.parametrize(
    "name,canon",
    [
        ("view_channel", "read_messages"),
        ("use_external_emojis", "external_emojis"),
        ("send_messages", "send_messages"),
    ],
)
def test_permission_names_are_normalised(name, canon):
    b = bp.parse(f"name: x\neveryone_lacks: [{name}]\nroles: [{{name: R, permissions: [{name}]}}]")
    assert b.everyone_lacks == [canon] and b.roles[0].permissions == [canon]


def test_unknown_permission_names_are_refused():
    with pytest.raises(bp.BlueprintError, match="unknown permission"):
        bp.parse("name: x\neveryone_lacks: [send_message]")


def test_everyone_lacking_view_makes_new_things_private():
    out = bp.compile_plan(
        bp.parse(
            "name: x\neveryone_lacks: [view_channel]\n"
            "categories: [{name: C, channels: [{name: a}]}]\nchannels: [{name: b}]"
        ),
        r16.target(),
    )
    creates = [a for a in out.actions if a["op"].startswith("create_")]
    assert creates and all(a.get("private") for a in creates)
    assert any("made private" in n for n in out.notes)
