"""Review round 23: a blueprint stopped part way rolls back what it made."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_claude_refusals as t
import tests.unit.test_round20 as r20

cb = t.cb


async def test_off_part_way_through_a_blueprint_removes_what_it_made(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    r20.wire(g)
    view = await r20.dry_run(cog)
    orig = g.create_text_channel

    async def create_then_off(name, **kw):
        c = await orig(name, **kw)
        cog.set_enabled(False)  # Mal says "claude off" right after the channel is made
        return c

    g.create_text_channel = create_then_off
    out = await cog.apply(view.pending)
    assert any(x.startswith("Stopped before step") for x in out)
    assert any("removed channel staff-chat" in x for x in out)
    made = next(c for c in g.channels if c.name == "staff-chat")
    assert made.calls[-1][0] == "delete"
