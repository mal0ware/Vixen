"""Review round 17: read-only stays read-only for roles given permissions back; age
restriction is kept on voice channels and named when an existing channel lacks it."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_round16 as r16
from vixen.services import blueprint as bp

cb = t.cb


def test_read_only_channel_gives_nothing_back_that_it_denies():
    src = tb.snapshot(
        roles={
            "2": {
                "name": "Verified",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["send_messages"],
            }
        },
        channels={
            "11": tb.ch("rules", overwrites={"role:1": {"allow": [], "deny": ["send_messages"]}})
        },
    )
    src["roles"]["1"]["perms"] = [p for p in r16.FULL if p != "send_messages"]
    out = bp.compile_plan(bp.parse(bp.export(src)), r16.target())
    give_backs = [a for a in out.actions if a.get("target") == "Verified"]
    assert all("send_messages" not in a.get("allow", []) for a in give_backs)


def test_category_deny_is_not_given_back_either():
    text = (
        "name: x\neveryone_lacks: [send_messages]\n"
        "roles: [{name: Verified, permissions: [send_messages]}]\n"
        "categories: [{name: News, deny_everyone: [send_messages], channels: [{name: a}]}]"
    )
    out = bp.compile_plan(bp.parse(text), r16.target())
    assert not [a for a in out.actions if a.get("target") == "Verified"]


def test_age_restricted_voice_is_copied():
    c = tb.ch("after-dark", "voice")
    c["nsfw"] = True
    out = bp.compile_plan(bp.parse(bp.export(tb.snapshot(channels={"11": c}))), tb.snapshot())
    assert out.actions[0] == {"op": "create_voice_channel", "name": "after-dark", "nsfw": True}


async def test_voice_nsfw_reaches_discord(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    made = {}

    async def create_voice_channel(name, **kw):
        made.update(kw)

    g.create_voice_channel = create_voice_channel
    a = await cog.pin(g, {"op": "create_voice_channel", "name": "v", "nsfw": True})
    assert "age-restricted" in cog.describe(a)
    await cog.apply(cb.Pending(t.MANAGED, [a], generation=cog.generation))
    assert made["nsfw"] is True


def test_existing_channel_without_age_restriction_is_named():
    snap = tb.snapshot(channels={"11": tb.ch("general")})
    notes = bp.compile_plan(
        bp.parse("name: x\nchannels: [{name: general, nsfw: true}]"), snap
    ).notes
    assert any("NOT age-restricted" in n for n in notes)


def test_server_only_permissions_are_not_channel_denies():
    out = bp.compile_plan(
        bp.parse(
            "name: x\neveryone_lacks: [change_nickname, send_messages]\nchannels: [{name: a}]"
        ),
        r16.target(),
    )
    (deny,) = [a for a in out.actions if a["op"] == "set_channel_permissions"]
    assert deny["deny"] == ["send_messages"]
    assert any("server-wide only" in n and "change_nickname" in n for n in out.notes)
