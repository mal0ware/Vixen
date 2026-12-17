"""Review round 14: a category's @everyone denies reach its new channels on their own."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER


def test_category_deny_everyone_becomes_each_channels_own_step():
    text = (
        "name: x\ncategories: [{name: News, deny_everyone: [send_messages], "
        "channels: [{name: updates}]}]"
    )
    steps = bp.compile_plan(bp.parse(text), tb.snapshot()).actions
    denies = [(a["channel"], a["deny"]) for a in steps if a["op"] == "set_channel_permissions"]
    assert denies == [("News", ["send_messages"]), ("updates", ["send_messages"])]


def test_view_deny_for_everyone_means_private():
    b = bp.parse(
        "name: x\ncategories: [{name: Staff, deny_everyone: [view_channel], "
        "channels: [{name: mod-chat, deny_everyone: [read_messages]}]}]"
    )
    assert b.categories[0].private and b.categories[0].deny_everyone == []
    assert b.categories[0].channels[0].private
    snap = tb.snapshot(channels={"11": tb.ch("secret")})
    notes = bp.compile_plan(
        bp.parse("name: x\nchannels: [{name: secret, deny_everyone: [view_channel]}]"), snap
    ).notes
    assert any("PUBLIC" in n for n in notes)


def test_existing_things_lacking_a_wanted_deny_are_named():
    snap = tb.snapshot(
        channels={"10": tb.ch("News", "category"), "11": tb.ch("updates", category="10")}
    )
    text = (
        "name: x\ncategories: [{name: News, deny_everyone: [send_messages], "
        "channels: [{name: updates}, {name: fresh}]}]"
    )
    out = bp.compile_plan(bp.parse(text), snap)
    assert any(
        "category News already exists without @everyone deny send_messages" in n for n in out.notes
    )
    assert any(
        "#updates already exists without @everyone deny send_messages" in n for n in out.notes
    )
    fresh = next(a for a in out.actions if a.get("name") == "fresh")
    assert fresh["own_permissions"] is True
    assert {
        "op": "set_channel_permissions",
        "channel": "fresh",
        "ref_step": 1,
        "target": "@everyone",
        "deny": ["send_messages"],
    } in out.actions


async def test_category_deny_holds_with_a_stale_cache(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    created = {}

    class Stale(t.FakeChannel):
        async def set_permissions(self, target, **kw):
            self.calls.append(("set_permissions", target, kw))  # like discord.py: no cache update

    async def create_category(name, **kw):
        c = Stale(name, 800)
        c.overwrites = dict(kw.get("overwrites") or {})
        g.channels.append(c)
        g.categories = [c]
        return c

    async def create_text_channel(name, **kw):
        c = Stale(name, 801)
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
            "blueprint": "name: x\ncategories: [{name: News, deny_everyone: [send_messages], "
            "channels: [{name: updates}]}]",
        },
    )
    out = await cog.apply(m.replies[-1][1]["view"].pending)
    assert all(x.startswith(f"{i}. ok") for i, x in enumerate(out, 1)), out
    calls = [c for c in created["updates"].calls if c[0] == "set_permissions"]
    assert calls and calls[0][2]["overwrite"].send_messages is False
