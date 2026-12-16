"""Review round 16: steps on one channel and target never undo each other; every
permission @everyone lacks is covered."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER
FULL = ["read_messages", *bp.EVERYDAY]


def target():
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Verified",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": [],
            }
        }
    )
    snap["roles"]["1"]["perms"] = list(FULL)
    return snap


def test_everyday_names_are_the_snapshots_names():
    names = {n for n, _ in discord.Permissions()}
    assert set(bp.EVERYDAY) <= names and "external_emojis" in bp.EVERYDAY
    assert "mention_everyone" in bp.EVERYDAY


def test_hide_and_give_back_merge_into_one_step():
    text = (
        "name: x\neveryone_lacks: [send_messages]\n"
        "roles: [{name: Verified, permissions: [send_messages]}]\n"
        "channels: [{name: verify-here, hidden_from: [Verified]}]"
    )
    out = bp.compile_plan(bp.parse(text), target())
    steps = [
        a for a in out.actions if a["op"] == "set_channel_permissions" and a["target"] == "Verified"
    ]
    assert len(steps) == 1
    assert steps[0]["deny"] == ["view_channel"] and steps[0]["allow"] == ["send_messages"]


def test_read_only_and_lacks_merge_without_losing_denies():
    text = (
        "name: x\neveryone_lacks: [add_reactions, attach_files]\n"
        "channels: [{name: news, read_only: true}]"
    )
    out = bp.compile_plan(bp.parse(text), target())
    (ev,) = [
        a
        for a in out.actions
        if a["op"] == "set_channel_permissions" and a["target"] == "@everyone"
    ]
    assert set(ev["deny"]) == {"add_reactions", "attach_files", "send_messages"}


def test_merge_keeps_step_numbers_right():
    text = (
        "name: x\neveryone_lacks: [send_messages]\n"
        "categories: [{name: A, hidden_from: [Verified], channels: [{name: one}]}]\n"
        "channels: [{name: two, read_only: true}]"
    )
    out = bp.compile_plan(bp.parse(text), target())
    for a in out.actions:
        if a.get("ref_step"):
            made = out.actions[a["ref_step"] - 1]
            assert made["op"].startswith("create_") and made["name"] == a["channel"]


def test_mention_everyone_lack_is_copied():
    src = tb.snapshot(channels={"11": tb.ch("general")})
    src["roles"]["1"]["perms"] = [p for p in FULL if p != "mention_everyone"]
    out = bp.compile_plan(bp.parse(bp.export(src)), target())
    deny = next(a for a in out.actions if a["op"] == "set_channel_permissions")
    assert deny["deny"] == ["mention_everyone"] and deny["target"] == "@everyone"


def test_roles_are_not_given_back_powers():
    text = (
        "name: x\neveryone_lacks: [mention_everyone, send_messages]\n"
        "roles: [{name: Mods, permissions: [mention_everyone, send_messages]}]\n"
        "channels: [{name: general}]"
    )
    out = bp.compile_plan(bp.parse(text), target(), grantable=cb.grantable)
    allow = next(a for a in out.actions if a.get("target") == "Mods")
    assert allow["allow"] == ["send_messages"]
    assert any("can't be given back mention_everyone" in n for n in out.notes)


async def test_two_steps_on_one_pair_build_on_each_other_with_a_stale_cache(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    general = g.channels[3]

    async def stale_set(target, **kw):
        general.calls.append(("set_permissions", target, kw))  # no cache update

    general.set_permissions = stale_set
    steps = [
        await cog.pin(
            g,
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "Member",
                "deny": ["view_channel"],
            },
        ),
        await cog.pin(
            g,
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "Member",
                "allow": ["send_messages"],
            },
        ),
    ]
    out = await cog.apply(cb.Pending(MANAGED, steps, generation=cog.generation))
    assert all(x.startswith(f"{i}. ok") for i, x in enumerate(out, 1)), out
    last = general.calls[-1][2]["overwrite"]
    assert last.view_channel is False and last.send_messages is True
