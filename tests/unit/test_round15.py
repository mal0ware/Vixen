"""Review round 15: a "verify to chat" source stays closed in the copy; uncached roles in
copied category overwrites stay roles."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
FULL = ["read_messages", *bp.EVERYDAY]


def source():
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Member",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["send_messages", "connect"],
            }
        },
        channels={"11": tb.ch("general"), "12": tb.ch("Lounge", "voice", position=1)},
    )
    return snap


def target():
    snap = tb.snapshot()
    snap["roles"]["1"]["perms"] = list(FULL)  # a default @everyone
    return snap


def test_export_records_what_everyone_lacks():
    b = bp.parse(bp.export(source()))
    assert "send_messages" in b.everyone_lacks and "connect" in b.everyone_lacks


def test_verify_to_chat_copy_is_not_more_open():
    out = bp.compile_plan(bp.parse(bp.export(source())), target())
    perms = [a for a in out.actions if a["op"] == "set_channel_permissions"]
    for name in ("general", "Lounge"):
        deny = next(a for a in perms if a["channel"] == name and a["target"] == "@everyone")
        allow = next(a for a in perms if a["channel"] == name and a["target"] == "Member")
        assert deny["ref_step"] == allow["ref_step"]
        assert {"send_messages", "connect"} <= set(deny["deny"])
        assert set(allow["allow"]) == {"send_messages", "connect"}
    assert any("denies that to @everyone" in n for n in out.notes)
    assert cb.plan_problem(out.actions, cb.BLUEPRINT_MAX_STEPS, blueprint=True) is None


def test_nothing_extra_when_the_target_is_already_as_closed():
    out = bp.compile_plan(bp.parse(bp.export(source())), source())
    assert out.actions == []


async def test_uncached_role_in_a_category_stays_a_role_overwrite(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    staff = t.FakeRole("Staff", 1)
    cog.made()[staff.id] = staff  # created by this plan, not in Discord's cache yet
    cat = t.FakeChannel("Staff room", 50)
    cat.overwrites = {
        discord.Object(id=staff.id, type=discord.Role): discord.PermissionOverwrite(
            view_channel=True
        )
    }
    ow = cog.category_overwrites(cat, g)
    assert staff in ow and not any(isinstance(k, discord.Object) for k in ow)
