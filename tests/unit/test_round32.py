"""Review round 32: a source role named "Everyone" never breaks a copy."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_copy_never_more_open as e
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER


async def test_a_copy_with_an_everyone_role_reaches_approve(tmp_path):
    src = tb.snapshot(
        roles={
            "2": {
                "name": "Everyone",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["send_messages"],
            }
        },
        channels={
            "11": tb.ch("general"),
            "12": tb.ch(
                "club",
                position=1,
                overwrites={
                    "role:1": {"allow": [], "deny": ["read_messages"]},
                    "role:2": {"allow": ["read_messages"], "deny": []},
                },
            ),
            "13": tb.ch(
                "quiet", position=2, overwrites={"role:2": {"allow": [], "deny": ["read_messages"]}}
            ),
        },
    )
    src["roles"]["1"]["perms"] = sorted(e.FULL - {"send_messages"})
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.default_role.permissions = discord.Permissions(
        **{p: True for p in e.FULL if p in discord.Permissions.VALID_FLAGS}
    )
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": bp.export(src)}
    )
    shown = "\n".join(x for x, _ in m.replies)
    assert isinstance(m.replies[-1][1].get("view"), cb.ApproveView), shown[-500:]
    assert "named like @everyone" in shown
    assert "#quiet skipped" in shown  # it would need to hide from a role it can't name
