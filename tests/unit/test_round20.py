"""Review round 20: a blueprint is re-checked against the live server at Approve, fails
closed if a step fails, and denies use one spelling."""

import sys
from types import SimpleNamespace

sys.path.insert(0, ".")
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
import tests.unit.test_round16 as r16
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER
BP = "name: x\nroles: [{name: Newbie}]\nchannels: [{name: staff-chat, hidden_from: [Newbie]}]"


def wire(g):
    tu.wire_creation(g)
    for c in g.channels:
        c.type = SimpleNamespace(name="text")
        c.category, c.position = None, 0
    orig = g.create_text_channel

    async def create_text_channel(name, **kw):
        c = await orig(name, **kw)
        c.type, c.category, c.position = SimpleNamespace(name="text"), None, 0
        c.overwrites = dict(kw.get("overwrites") or {})
        return c

    g.create_text_channel = create_text_channel


async def dry_run(cog):
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": BP})
    return m.replies[-1][1]["view"]


async def test_a_second_approval_of_the_same_dry_run_is_refused(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    wire(g)
    first, second = await dry_run(cog), await dry_run(cog)
    i = t.fake_interaction(OWNER)
    await first.approve.callback(i)
    assert "changed since" not in str(i.response.sent)
    n = len(g.channels)
    i2 = t.fake_interaction(OWNER)
    await second.approve.callback(i2)
    assert "changed since the dry run" in str(i2.response.sent)
    assert len(g.channels) == n  # no second #staff-chat


async def test_a_failed_blueprint_step_removes_what_it_made(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    wire(g)
    view = await dry_run(cog)
    orig = g.create_text_channel

    async def create_then_break(name, **kw):
        c = await orig(name, **kw)

        async def forbidden(*a, **k):
            raise PermissionError("Forbidden")

        c.set_permissions = forbidden
        return c

    g.create_text_channel = create_then_break
    out = await cog.apply(view.pending)
    assert any("Stopped: a blueprint step failed" in x for x in out)
    made = next(c for c in g.channels if c.name == "staff-chat")
    assert made.calls and made.calls[-1][0] == "delete"
    assert cog.undo_plan(t.MANAGED) is None


def test_deny_everyone_aliases_match_give_backs():
    text = (
        "name: x\neveryone_lacks: [external_emojis]\n"
        "roles: [{name: Verified, permissions: [external_emojis]}]\n"
        "channels: [{name: a, deny_everyone: [use_external_emojis]}]"
    )
    b = bp.parse(text)
    assert b.channels[0].deny_everyone == ["external_emojis"]
    out = bp.compile_plan(b, r16.target())
    assert not [x for x in out.actions if x.get("target") == "Verified"]
