"""Review round 31: a role named "Everyone" never stands in for @everyone."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_round16 as r16
from vixen.services import blueprint as bp

cb = t.cb


def test_a_role_named_everyone_is_skipped():
    out = bp.compile_plan(
        bp.parse("name: x\nroles: [{name: Everyone}]\nchannels: [{name: news, read_only: true}]"),
        tb.snapshot(),
    )
    assert not [a for a in out.actions if a["op"] == "create_role"]
    assert any("confused with @everyone" in n for n in out.notes)


async def test_everyone_target_is_always_the_servers_own_role(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    ahead = {"role": {"everyone": 1}, "category": {}, "channel": {}, "steps": []}
    a = await cog.pin(
        g,
        {
            "op": "set_channel_permissions",
            "channel": "general",
            "target": "@everyone",
            "deny": ["send_messages"],
        },
        ahead,
    )
    assert a["_ids"]["target"] == g.default_role.id


def test_existing_category_denies_are_not_given_back():
    snap = r16.target()
    snap["roles"]["3"] = {
        "name": "Muted",
        "position": 2,
        "color": "#000000",
        "hoist": False,
        "mentionable": False,
        "managed": False,
        "perms": [],
    }
    snap["channels"]["10"] = tb.ch(
        "Talk", "category", overwrites={"role:3": {"allow": [], "deny": ["send_messages"]}}
    )
    text = (
        "name: x\neveryone_lacks: [send_messages]\n"
        "roles: [{name: Verified, permissions: [send_messages]}]\n"
        "categories: [{name: Talk, channels: [{name: chat}]}]"
    )
    out = bp.compile_plan(bp.parse(text), snap)
    assert not any("send_messages" in a.get("allow", []) for a in out.actions)
