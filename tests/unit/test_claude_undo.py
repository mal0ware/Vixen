"""Architect phase 2: every write shows a before/after preview and can be undone.

Undo is itself a plan: shown in full, owner-approved, one level deep, voided by
"claude off", and it re-checks safety on the live server like any other plan.
"""

import sys
from types import SimpleNamespace

import discord
import pytest

sys.path.insert(0, ".")
import tests.unit.test_claude_refusals as t

cb = t.cb
MANAGED, OWNER, STRANGER = t.MANAGED, t.OWNER, t.STRANGER


class Created:
    def __init__(self, oid, name):
        self.id, self.name = oid, name
        self.overwrites = {}


def wire_creation(g):
    """Fake create_* that add real fakes to the guild, like Discord does."""

    async def create_role(**kw):
        r = t.FakeRole(kw["name"], 1, {})
        g.roles.append(r)
        return r

    async def create_text_channel(name, **kw):
        c = t.FakeChannel(name, 700 + len(g.channels))
        g.channels.append(c)
        return c

    async def create_category(name, **kw):
        c = t.FakeChannel(name, 800 + len(g.channels))
        g.channels.append(c)
        return c

    g.create_role, g.create_text_channel, g.create_category = (
        create_role,
        create_text_channel,
        create_category,
    )


async def applied(cog, actions):
    g = cog.bot.guilds[0]
    pinned = [await cog.pin(g, a) for a in actions]
    out = await cog.apply(cb.Pending(MANAGED, pinned, generation=cog.generation))
    return pinned, out


async def undo(cog):
    p = cog.undo_plan(MANAGED)
    assert p is not None and p.is_undo
    return p, await cog.apply(p)


# ---------------------------------------------------------------- previews


async def test_edit_role_preview_shows_before_and_after(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    a = await cog.pin(
        g, {"op": "edit_role", "role": "Member", "name": "Members", "grant": ["attach_files"]}
    )
    line = cog.describe(a)
    assert "name: Member to Members" in line and "permissions +attach\\_files" in line


async def test_overwrite_preview_lists_each_permission(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    a = await cog.pin(
        g,
        {
            "op": "set_channel_permissions",
            "channel": "general",
            "target": "@everyone",
            "deny": ["send_messages"],
        },
    )
    assert "send\\_messages: inherit to deny" in cog.describe(a)


@pytest.mark.parametrize("op,key", [("delete_channel", "channel"), ("delete_role", "role")])
async def test_deletes_say_they_cannot_be_undone(tmp_path, op, key):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    a = await cog.pin(g, {"op": op, key: "general" if key == "channel" else "Member"})
    assert "can't be undone" in cog.describe(a)


async def test_preview_text_from_the_server_is_cleaned(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    t.role_named(g, "Member").name = "Mem\nber **bold**"
    a = await cog.pin(g, {"op": "edit_role", "role": "Mem\nber **bold**", "name": "Plain"})
    line = cog.describe(a)
    assert "\n" not in line and "**bold**" not in line


# ---------------------------------------------------------------- undo routes


async def test_undo_create_role_deletes_it(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    wire_creation(g)
    _, out = await applied(cog, [{"op": "create_role", "name": "Readers"}])
    new = t.role_named(g, "Readers")
    _, out = await undo(cog)
    assert out[0].startswith("1. ok") and new.calls[0][0] == "delete"


async def test_undo_create_channels_deletes_them_in_reverse(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    wire_creation(g)
    await applied(
        cog,
        [{"op": "create_category", "name": "Proj"}, {"op": "create_text_channel", "name": "plans"}],
    )
    p, out = await undo(cog)
    assert [a["name"] for a in p.actions] == ["plans", "Proj"]
    assert all(x.startswith(f"{i}. ok") for i, x in enumerate(out, 1))


async def test_undo_edit_role_restores_everything(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    r = t.role_named(g, "Member")
    r.permissions = discord.Permissions(send_messages=True)
    await applied(
        cog,
        [{"op": "edit_role", "role": "Member", "name": "Members", "grant": ["attach_files"]}],
    )
    _, out = await undo(cog)
    assert out[0].startswith("1. ok")
    kw = r.calls[-1][1]
    assert (
        kw["name"] == "Member"
        and kw["permissions"].value == discord.Permissions(send_messages=True).value
    )


async def test_undo_overwrite_restores_the_old_pair(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    general = g.channels[3]
    member = t.role_named(g, "Member")
    general.overwrites[member] = discord.PermissionOverwrite(attach_files=True)
    await applied(
        cog,
        [
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "Member",
                "deny": ["attach_files"],
            }
        ],
    )
    _, out = await undo(cog)
    assert out[0].startswith("1. ok")
    restored = general.calls[-1][2]["overwrite"]
    assert restored.attach_files is True


async def test_undo_member_role_takes_it_back(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    await applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    _, out = await undo(cog)
    assert out[0].startswith("1. ok") and g.members[0].calls[-1][0] == "remove"


async def test_undo_send_deletes_only_vixens_message(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.me.id = 999
    general = g.channels[3]
    deleted = []
    sent = SimpleNamespace(id=4242, author=SimpleNamespace(id=999))

    async def delete():
        deleted.append(1)

    sent.delete = delete

    async def send(content, **kw):
        return sent

    async def fetch_message(mid):
        assert mid == 4242
        return sent

    general.send, general.fetch_message = send, fetch_message
    await applied(cog, [{"op": "send_message", "channel": "general", "content": "hi"}])
    _, out = await undo(cog)
    assert out[0].startswith("1. ok") and deleted == [1]
    sent.author.id = 1  # someone else's message: refused
    cog.undo[MANAGED] = (
        cog.generation,
        cb.time.monotonic(),
        [
            {
                "op": "delete_message",
                "channel": "general",
                "_undo": True,
                "_ids": {"channel": general.id, "message": 4242},
            }
        ],
        99,
    )
    _, out = await undo(cog)
    assert "FAILED" in out[0]


# ---------------------------------------------------------------- undo refusals


@pytest.mark.parametrize("op", sorted(cb.UNDO_OPS))
def test_claude_cannot_ask_for_undo_ops(op):
    assert "never does" in cb.plan_problem([{"op": op}])


async def test_undo_ops_never_run_outside_an_undo_plan(tmp_path):
    cog = t.make_cog(tmp_path)
    step = {
        "op": "delete_created",
        "kind": "role",
        "name": "Member",
        "_undo": True,
        "_ids": {"target": t.role_named(cog.bot.guilds[0], "Member").id},
    }
    out = await cog.apply(cb.Pending(MANAGED, [step], generation=cog.generation))
    assert "not an op Vixen runs" in out[0]


async def test_undo_is_one_level_and_voided_by_off(tmp_path):
    cog = t.make_cog(tmp_path)
    await applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    await undo(cog)
    assert cog.undo_plan(MANAGED) is None  # undone already
    await applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    cog.set_enabled(False)
    cog.set_enabled(True)
    assert cog.undo_plan(MANAGED) is None


async def test_undo_expires(tmp_path, monkeypatch):
    cog = t.make_cog(tmp_path)
    await applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    now = cb.time.monotonic()
    monkeypatch.setattr(cb.time, "monotonic", lambda: now + cb.UNDO_WINDOW + 1)
    assert cog.undo_plan(MANAGED) is None


async def test_undo_rechecks_role_power(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    await applied(cog, [{"op": "remove_member_role", "member": "5", "role": "Member"}])
    t.role_named(g, "Member").permissions = discord.Permissions(administrator=True)
    _, out = await undo(cog)
    assert "FAILED" in out[0] and [c[0] for c in g.members[0].calls] == ["remove"]


async def test_undo_never_restores_a_power(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    member = t.role_named(g, "Member")
    cog.undo[MANAGED] = (
        cog.generation,
        cb.time.monotonic(),
        [
            {
                "op": "restore_overwrite",
                "channel": "general",
                "target": "Member",
                "_before": [discord.Permissions(manage_messages=True).value, 0],
                "_after": [0, 0],
                "_undo": True,
                "_ids": {"channel": g.channels[3].id, "target": member.id},
            }
        ],
        99,
    )
    _, out = await undo(cog)
    assert "FAILED" in out[0] and g.channels[3].calls == []


async def test_deletes_leave_nothing_to_undo(tmp_path):
    cog = t.make_cog(tmp_path)
    await applied(cog, [{"op": "delete_channel", "channel": "general"}])
    assert cog.undo_plan(MANAGED) is None


# ---------------------------------------------------------------- buttons


async def test_done_message_offers_undo_to_the_owner_only(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    pinned = [await cog.pin(g, {"op": "add_member_role", "member": "5", "role": "Member"})]
    view = cb.ApproveView(cog, cb.Pending(MANAGED, pinned, generation=cog.generation))
    i = t.fake_interaction(OWNER)
    await view.approve.callback(i)
    _, _text, kw = i.followup.sent[-1]
    undo_view = kw["view"]
    assert isinstance(undo_view, cb.UndoView)
    assert await undo_view.interaction_check(t.fake_interaction(STRANGER)) is False
    i2 = t.fake_interaction(OWNER)
    await undo_view.undo.callback(i2)
    _, body, kw2 = i2.response.sent[-1]
    assert body.startswith("Undo plan (1 steps)") and isinstance(kw2["view"], cb.ApproveView)
    assert kw2["view"].pending.is_undo
