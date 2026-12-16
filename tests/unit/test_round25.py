"""Review round 25: "@Mods" is its own role; a fuzz of random servers through the model."""

import itertools
import random
import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_copy_never_more_open as e
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER
BP = (
    'name: x\nroles: [{name: "@Mods"}]\n'
    'channels: [{name: secret, private_to: ["@Mods"]}, {name: quiet, hidden_from: ["@Mods"]}]'
)


async def plan_text(cog):
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": BP})
    return "\n".join(x for x, _ in m.replies).replace("\\", ""), m


async def test_at_named_role_is_not_mistaken_for_an_existing_role(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    mods = t.FakeRole("Mods", 1)
    g.roles.append(mods)
    text, _ = await plan_text(cog)
    assert str(mods.id) not in text
    assert "private_to_roles=@Mods [made in step 1]" in text
    assert "target=@Mods [made in step 1]" in text


async def test_at_named_role_works_without_a_similar_role(tmp_path):
    cog = t.make_cog(tmp_path)
    text, m = await plan_text(cog)
    assert isinstance(m.replies[-1][1].get("view"), cb.ApproveView), text


def test_bot_roles_are_listed_as_left_out():
    snap = tb.snapshot(
        roles={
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
    )
    assert "role MEE6: run by a bot or integration" in bp.export(snap)


def test_fuzz_random_servers_never_copy_more_open():
    """Seeded: random @everyone and role overwrites on a loose channel, for both @everyone
    setups; no member may gain anything in the copy."""
    rng = random.Random(20261217)
    perms = ["read_messages", "send_messages", "add_reactions", "attach_files", "connect"]
    for _ in range(300):
        ows = {}
        for who in ["@everyone", *e.ROLES]:
            if rng.random() < 0.6:
                allow = {p for p in perms if rng.random() < 0.25}
                deny = {p for p in perms if rng.random() < 0.25} - allow
                if who == "@everyone":
                    allow = set()  # sources rarely allow to @everyone; plans can't
                ows[who] = (allow, deny)
        everyone = e.EVERYONE[rng.choice(sorted(e.EVERYONE))]
        src = e.source_snapshot(everyone, ows)
        target = tb.snapshot()
        target["roles"]["1"]["perms"] = sorted(e.FULL)
        out = bp.compile_plan(bp.parse(bp.export(src)), target, grantable=cb.grantable)
        copy_ows = e.copy_overwrites(out.actions)
        copy_roles = e.copy_role_perms(out.actions)
        for n in range(len(e.ROLES) + 1):
            for member in itertools.combinations(e.ROLES, n):
                before = e.effective(member, e.ROLES, everyone, ows)
                after = e.effective(member, copy_roles, e.FULL, copy_ows)
                assert not (after - before), (ows, member, sorted(after - before))
