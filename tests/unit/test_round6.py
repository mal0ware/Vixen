"""Review round 6: nothing approved is cut, undo re-checks like a plan, blueprint
privacy per role, realistic exports, and V6 limits."""

import sys
from types import SimpleNamespace

import discord
import pytest

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER


# ---------------------------------------------------------------- V4


async def test_long_topic_is_shown_in_full_in_preview_and_undo(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    general = g.channels[3]
    old = "old topic " + "o" * 400
    general.topic = old

    async def edit(**kw):
        for k, v in kw.items():
            if k != "reason":
                setattr(general, k, v)

    general.edit = edit
    new = "new topic " + "n" * 400
    _, _out = await tu.applied(cog, [{"op": "edit_channel", "channel": "general", "topic": new}])
    p = cog.undo_plan(MANAGED)
    line = cog.describe(p.actions[0]).replace("\\", "")
    assert old in line and new in line


async def test_undo_will_not_delete_a_role_that_became_restricting(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    tu.wire_creation(g)
    await tu.applied(cog, [{"op": "create_role", "name": "Quiet"}])
    quiet = t.role_named(g, "Quiet")
    g.channels[3].overwrites[quiet] = discord.PermissionOverwrite(send_messages=False)
    _, out = await tu.undo(cog)
    assert "FAILED" in out[0] and "undoes moderation" in out[0] and quiet.calls == []


async def test_undo_steps_stop_when_the_server_leaves_the_managed_list(tmp_path):
    cog = t.make_cog(tmp_path)
    await tu.applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    p = cog.undo_plan(MANAGED)
    real = cog.live_problem
    calls = []

    def leave_after_first(pp):
        calls.append(1)
        if len(calls) > 2:  # 1: the Approve check, 2: step 1, 3: step 2
            cog.managed = set()
        return real(pp)

    cog.live_problem = leave_after_first
    p.actions.append(dict(p.actions[0]))
    out = await cog.apply(p)
    assert out[0].startswith("1. ok") and out[1].startswith("Stopped before step 2")


def test_long_result_lines_are_wrapped_not_lost():
    text = "head\n" + "x" * 4000 + "\nlast line"
    wrapped = cb.wrap_long(text, 1900)
    parts = cb.split_plan(wrapped, 1900)
    assert parts is not None and "last line" in parts[-1]


async def test_undo_preview_names_fields_changed_since(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    r = t.role_named(g, "Member")
    await tu.applied(cog, [{"op": "edit_role", "role": "Member", "name": "Members", "hoist": True}])
    r.name = "Renamed by hand"
    line = cog.describe(cog.undo_plan(MANAGED).actions[0])
    assert "name: changed since, left alone" in line and "hoist: True to False" in line


async def test_category_delete_says_channels_stay(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    cat = t.FakeChannel("Old", 70)
    cat.type = SimpleNamespace(name="category")
    g.channels.append(cat)
    a = await cog.pin(g, {"op": "delete_channel", "channel": "Old"})
    assert "its channels stay" in cog.describe(a)


# ---------------------------------------------------------------- V5


def test_export_keeps_per_role_hiding():
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Newbies",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": [],
            }
        },
        channels={
            "11": tb.ch(
                "no-newbies",
                overwrites={
                    "role:2": {"allow": [], "deny": ["read_messages"]},
                    "member:9": {"allow": ["send_messages"], "deny": []},
                },
            )
        },
    )
    text = bp.export(snap)
    assert "# Left out: #no-newbies: an allow set for one member (the copy is stricter)" in text
    b = bp.parse(text)
    assert b.channels[0].hidden_from == ["Newbies"]
    steps = bp.compile_plan(b, tb.snapshot(roles=snap["roles"])).actions
    assert steps[-1] == {
        "op": "set_channel_permissions",
        "channel": "no-newbies",
        "target": "Newbies",
        "deny": ["view_channel"],
        "ref_step": 1,
    }


def test_export_notes_channel_kinds_it_cannot_express():
    snap = tb.snapshot(
        channels={"11": tb.ch("announcements", "news"), "12": tb.ch("ideas", "forum")}
    )
    text = bp.export(snap)
    assert "news channels aren't in blueprints yet" in text
    assert "forum channels aren't in blueprints yet" in text


def test_emoji_names_are_skipped_with_a_note_not_refused():
    out = bp.compile_plan(
        bp.parse('name: x\nchannels: [{name: "\U0001f4e2-news"}, {name: general}]'),
        tb.snapshot(),
    )
    assert [a["name"] for a in out.actions] == ["general"]
    assert any("skipped" in n for n in out.notes)


def test_gated_servers_drop_view_from_roles():
    text = "name: x\nroles: [{name: Member, permissions: [read_messages, send_messages]}]"
    out = bp.compile_plan(bp.parse(text), tb.snapshot(), gated=True)
    assert out.actions[0]["permissions"] == ["send_messages"]
    assert any("View Channel left out" in n for n in out.notes)


async def test_hidden_from_on_a_new_category_works_end_to_end(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x")  # blueprints run in a DM
    await cog.deliver(
        m,
        {
            "reply": "bp",
            "actions": [],
            "guild": "Mal's server",
            "blueprint": "name: x\ncategories: [{name: Lab, hidden_from: [Member]}]",
        },
    )
    text, kw = m.replies[-1]
    assert isinstance(kw["view"], cb.ApproveView)
    assert "Lab [made in step 1]" in text.replace("\\", "")


def test_realistic_size_fits():
    chans = "".join(f"  - {{name: c{i}, topic: {'t' * 40}}}\n" for i in range(100))
    b = bp.parse("name: big\nchannels:\n" + chans)
    assert len(bp.compile_plan(b, tb.snapshot()).actions) == 100 <= cb.BLUEPRINT_MAX_STEPS


async def test_export_by_name_from_inside_another_server(tmp_path):
    cog = t.make_cog(tmp_path)
    a, other = cog.bot.guilds
    a.member_count = other.member_count = 1
    other.owner_id = OWNER
    dms = []

    async def dm(text, **kw):
        dms.append(text)

    async def reply(text, **kw):
        pass

    ctx = SimpleNamespace(
        author=SimpleNamespace(id=OWNER, send=dm),
        guild=a,
        message=t.FakeMessage(OWNER, "!blueprint export", guild=a),
        reply=reply,
    )
    await cb.ClaudeBridge.blueprint_cmd.callback(cog, ctx, arg="export Other place")
    assert dms and "Other place" in dms[0]


# ---------------------------------------------------------------- V6


async def test_scheduled_posts_need_a_text_channel(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    v = t.FakeChannel("lounge", 61)
    v.type = SimpleNamespace(name="voice")
    g.channels.append(v)
    out = await t.run(
        cog, [{"op": "schedule_post", "channel": "lounge", "content": "x", "at": "in 1h"}]
    )
    assert "FAILED" in out[0] and "text or announcement" in out[0]


@pytest.mark.parametrize(
    "a,why",
    [
        ({"op": "remind_me", "text": "x" * 501, "at": "in 1h"}, "500"),
        (
            {
                "op": "create_event",
                "name": "n" * 101,
                "start": "in 1d",
                "end": "in 2d",
                "location": "L",
            },
            "name",
        ),
        (
            {
                "op": "create_event",
                "name": "n",
                "start": "in 1d",
                "end": "in 2d",
                "location": "L" * 101,
            },
            "location",
        ),
        (
            {
                "op": "create_event",
                "name": "n",
                "start": "in 1d",
                "end": "in 2d",
                "location": "L",
                "description": "d" * 1001,
            },
            "description",
        ),
    ],
)
async def test_lengths_are_checked_before_approval(tmp_path, a, why):
    cog = t.make_cog(tmp_path)
    out = await t.run(cog, [a])
    assert "FAILED when shown" in out[0] and why in out[0]


async def test_event_preview_shows_end_and_location(tmp_path):
    cog = t.make_cog(tmp_path)
    a = await cog.pin(
        cog.bot.guilds[0],
        {
            "op": "create_event",
            "name": "Meetup",
            "start": "in 1d",
            "end": "in 2d",
            "location": "Library",
        },
    )
    line = cog.describe(a)
    assert line.count("UTC") == 2 and "at Library" in line
