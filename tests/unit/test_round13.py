"""Review round 13: a copy is never more open than its source."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER
STAFF = {
    "name": "Staff",
    "position": 2,
    "color": "#000000",
    "hoist": False,
    "mentionable": False,
    "managed": False,
    "perms": [],
}


def round_trip(snap):
    return bp.compile_plan(bp.parse(bp.export(snap)), tb.snapshot(roles=snap["roles"]))


def test_locked_staff_voice_keeps_its_lock():
    snap = tb.snapshot(
        roles={"2": STAFF},
        channels={
            "13": tb.ch(
                "Staff Room",
                "voice",
                overwrites={
                    "role:1": {"allow": [], "deny": ["connect"]},
                    "role:2": {"allow": ["connect"], "deny": []},
                },
            )
        },
    )
    steps = round_trip(snap).actions
    assert steps[0]["op"] == "create_voice_channel"
    assert {
        "op": "set_channel_permissions",
        "channel": "Staff Room",
        "ref_step": 1,
        "target": "@everyone",
        "deny": ["connect"],
    } in steps


def test_history_hidden_channel_keeps_it_hidden():
    snap = tb.snapshot(
        channels={
            "11": tb.ch(
                "archive", overwrites={"role:1": {"allow": [], "deny": ["read_message_history"]}}
            )
        }
    )
    steps = round_trip(snap).actions
    assert steps[1]["deny"] == ["read_message_history"] and steps[1]["target"] == "@everyone"


def test_read_only_and_other_denies_share_one_step():
    snap = tb.snapshot(
        channels={
            "11": tb.ch(
                "news",
                overwrites={"role:1": {"allow": [], "deny": ["send_messages", "add_reactions"]}},
            )
        }
    )
    steps = round_trip(snap).actions
    (deny,) = [a for a in steps if a["op"] == "set_channel_permissions"]
    assert sorted(deny["deny"]) == ["add_reactions", "send_messages"]


def test_nsfw_channels_stay_age_restricted():
    c = tb.ch("after-dark")
    c["nsfw"] = True
    steps = round_trip(tb.snapshot(channels={"11": c})).actions
    assert steps[0] == {"op": "create_text_channel", "name": "after-dark", "nsfw": True}


async def test_nsfw_reaches_discord_and_the_preview(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)

    g.create_text_channel = create_text_channel
    a = await cog.pin(g, {"op": "create_text_channel", "name": "after-dark", "nsfw": True})
    assert "age-restricted" in cog.describe(a)
    await cog.apply(cb.Pending(t.MANAGED, [a], generation=cog.generation))
    assert made["nsfw"] is True


def test_a_role_deny_is_copied_exactly():
    snap = tb.snapshot(
        roles={"2": STAFF},
        channels={
            "11": tb.ch("ops", overwrites={"role:2": {"allow": [], "deny": ["send_messages"]}})
        },
    )
    steps = round_trip(snap).actions
    assert "private" not in steps[0]
    assert {
        "op": "set_channel_permissions",
        "channel": "ops",
        "ref_step": 1,
        "target": "Staff",
        "deny": ["send_messages"],
    } in steps
