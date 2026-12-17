"""Review round 26: notes are never thrown away, and existing things are checked role by role."""

import sys

import pytest

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER


def role(name, pos, perms=()):
    return {
        "name": name,
        "position": pos,
        "color": "#000000",
        "hoist": False,
        "mentionable": False,
        "managed": False,
        "perms": list(perms),
    }


async def test_nothing_to_create_still_shows_the_notes(tmp_path):
    cog = t.make_cog(tmp_path)
    import discord

    cog.bot.guilds[0].default_role.permissions = discord.Permissions(view_channel=True)
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m,
        {
            "reply": "bp",
            "actions": [],
            "guild": "Mal's server",
            "blueprint": "name: x\nchannels: [{name: general, private: true}]",
        },
    )
    text = "\n".join(x for x, _ in m.replies)
    assert "Nothing to create, but read the notes" in text and "PUBLIC" in text
    assert "has it all" not in text


def test_existing_channel_missing_a_role_deny_is_named():
    snap = tb.snapshot(roles={"2": role("Muted", 1)}, channels={"11": tb.ch("general")})
    notes = bp.compile_plan(
        bp.parse("name: x\nchannels: [{name: general, deny_roles: {Muted: [send_messages]}}]"),
        snap,
    ).notes
    assert any("without @Muted deny send_messages" in n for n in notes)


def test_existing_role_allow_undoing_read_only_is_named():
    snap = tb.snapshot(
        roles={"2": role("Staff", 1)},
        channels={
            "11": tb.ch(
                "rules",
                overwrites={
                    "role:1": {"allow": [], "deny": ["send_messages"]},
                    "role:2": {"allow": ["send_messages"], "deny": []},
                },
            )
        },
    )
    notes = bp.compile_plan(
        bp.parse("name: x\nchannels: [{name: rules, read_only: true}]"), snap
    ).notes
    assert any("lets @Staff send_messages" in n for n in notes)


def test_existing_role_with_extra_powers_is_named():
    snap = tb.snapshot(roles={"2": role("Member", 1, ["send_messages", "manage_messages"])})
    notes = bp.compile_plan(
        bp.parse("name: x\nroles: [{name: Member, permissions: [send_messages]}]"), snap
    ).notes
    assert any("more than the blueprint gives (manage_messages)" in n for n in notes)


@pytest.mark.parametrize("key", ["private_to", "hidden_from"])
def test_everyone_is_not_a_listable_role(key):
    """Since round 32: dropped or skipped with a note, never applied to a role."""
    out = bp.compile_plan(
        bp.parse(f'name: x\nchannels: [{{name: a, {key}: ["@everyone"]}}]'), tb.snapshot()
    )
    assert any("named like @everyone" in n for n in out.notes)
    assert not any(
        a.get("target", "").lower() == "@everyone" and a.get("allow") for a in out.actions
    )
