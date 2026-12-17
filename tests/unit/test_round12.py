"""Review round 12: hides never depend on Discord's cache; export lists what it drops."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER


def test_channels_in_a_new_category_get_its_hide_as_their_own_steps():
    text = "name: x\ncategories: [{name: Lounge, hidden_from: [Member], channels: [{name: chat}]}]"
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Member",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": [],
            }
        }
    )
    steps = bp.compile_plan(bp.parse(text), snap).actions
    hides = [(a["channel"], a["ref_step"]) for a in steps if a["op"] == "set_channel_permissions"]
    assert hides == [("Lounge", 1), ("chat", 3)]


async def test_hide_holds_even_when_discords_cache_is_stale(tmp_path):
    """Like discord.py: set_permissions doesn't update the cached category."""
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    created = {}

    class StaleChannel(t.FakeChannel):
        async def set_permissions(self, target, **kw):
            self.calls.append(("set_permissions", target, kw))  # no cache update

    async def create_category(name, **kw):
        c = StaleChannel(name, 800)
        c.overwrites = dict(kw.get("overwrites") or {})
        g.channels.append(c)
        g.categories = [c]
        return c

    async def create_text_channel(name, **kw):
        c = StaleChannel(name, 801)
        c.overwrites = dict(kw.get("overwrites") or {})
        created[name] = c
        g.channels.append(c)
        return c

    g.create_category, g.create_text_channel = create_category, create_text_channel
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(
        m,
        {
            "reply": "bp",
            "actions": [],
            "guild": "Mal's server",
            "blueprint": "name: x\ncategories: [{name: Lounge, hidden_from: [Member], "
            "channels: [{name: chat}]}]",
        },
    )
    out = await cog.apply(m.replies[-1][1]["view"].pending)
    assert all(x.startswith(f"{i}. ok") for i, x in enumerate(out, 1)), out
    member = t.role_named(g, "Member")
    hides = [c for c in created["chat"].calls if c[0] == "set_permissions" and c[1] is member]
    assert hides and hides[0][2]["overwrite"].view_channel is False


def test_export_lists_a_category_send_deny_and_bot_view_allows():
    roles = {
        "2": {
            "name": "MEE6",
            "position": 5,
            "color": "#000000",
            "hoist": False,
            "mentionable": False,
            "managed": True,
            "perms": [],
        }
    }
    chans = {
        "10": tb.ch(
            "Announcements",
            "category",
            overwrites={"role:1": {"allow": [], "deny": ["send_messages"]}},
        ),
        "11": tb.ch(
            "logs",
            overwrites={
                "role:1": {"allow": [], "deny": ["read_messages"]},
                "role:2": {"allow": ["read_messages"], "deny": []},
            },
        ),
    }
    text = bp.export(tb.snapshot(roles=roles, channels=chans))
    assert bp.parse(text).categories[0].deny_everyone == ["send_messages"]  # copied, not lost
    assert "the bot role MEE6 may see it" in text
    assert "voice user limit and bitrate" in text


def test_view_channel_alias_does_not_fake_a_missing_permission():
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Member",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["read_messages"],
            }
        }
    )
    out = bp.compile_plan(
        bp.parse("name: x\nroles: [{name: Member, permissions: [view_channel]}]"), snap
    )
    assert not any("exists without" in n for n in out.notes)


def test_limits_match_discords():
    assert bp.MAX_ROLES == 250 and bp.MAX_CHANNELS == 500
