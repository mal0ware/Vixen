"""Review round 10: steps point at what they mean, private creates keep denies, Discord's
default layout copies, topics with emoji, gated notes."""

import sys

import discord

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER


async def test_category_hide_lands_on_the_category_not_a_same_named_channel(tmp_path):
    cog = t.make_cog(tmp_path)
    text = (
        "name: x\ncategories:\n  - {name: Lobby, channels: [{name: staff}]}\n"
        "  - {name: Staff, hidden_from: [Member], channels: [{name: staff-chat}]}"
    )
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": text})
    shown = "\n".join(x for x, _ in m.replies).replace("\\", "")
    # steps: 1 Lobby, 2 #staff, 3 Staff, 4 hide on step 3, 5 #staff-chat
    assert "4. set_channel_permissions (channel=Staff [made in step 3]" in shown


async def test_ref_step_must_match_what_that_step_created(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x")
    tu_plan = {
        "reply": "bp",
        "actions": [],
        "guild": "Mal's server",
        "blueprint": "name: x\nchannels: [{name: a}]",
    }
    await cog.deliver(m, tu_plan)
    g = cog.bot.guilds[0]
    step = {
        "op": "set_channel_permissions",
        "channel": "other",
        "ref_step": 1,
        "target": "Member",
        "deny": ["view_channel"],
    }
    a = await cog.pin(g, {"op": "create_text_channel", "name": "a"})
    ahead = {"role": {}, "category": {}, "channel": {}, "steps": [a]}
    try:
        await cog.pin(g, step, ahead)
        raise AssertionError("should refuse")
    except LookupError as e:
        assert "doesn't create" in str(e)


def test_claude_cannot_send_ref_step():
    a = {
        "op": "set_channel_permissions",
        "channel": "x",
        "ref_step": 1,
        "target": "Member",
        "deny": ["view_channel"],
    }
    assert "doesn't take ref_step" in cb.plan_problem([a])


async def test_private_create_keeps_the_categorys_other_denies(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    me = t.FakeMember(999, "vixen")
    me.top_role = g.me.top_role
    g.me = me
    cat = t.FakeChannel("Announcements", 50)
    cat.overwrites = {g.default_role: discord.PermissionOverwrite(send_messages=False)}
    g.categories = [cat]
    g.channels.append(cat)
    made = {}

    async def create_text_channel(name, **kw):
        made.update(kw)

    g.create_text_channel = create_text_channel
    out = await t.run(
        cog,
        [
            {
                "op": "create_text_channel",
                "name": "news",
                "category": "Announcements",
                "private_to_roles": ["Member"],
            }
        ],
    )
    assert out[0].startswith("1. ok")
    everyone = made["overwrites"][g.default_role]
    assert everyone.view_channel is False and everyone.send_messages is False


def test_discords_default_layout_round_trips():
    snap = tb.snapshot(
        channels={
            "10": tb.ch("Text Channels", "category", position=0),
            "11": tb.ch("general", category="10", position=1),
            "12": tb.ch("Voice Channels", "category", position=2),
            "13": tb.ch("General", "voice", category="12", position=3),
        }
    )
    b = bp.parse(bp.export(snap))
    assert bp.compile_plan(b, snap).actions == []
    rebuilt = bp.compile_plan(b, tb.snapshot()).actions
    assert [(a["op"], a["name"]) for a in rebuilt] == [
        ("create_category", "Text Channels"),
        ("create_text_channel", "general"),
        ("create_category", "Voice Channels"),
        ("create_voice_channel", "General"),
    ]


def test_same_name_in_different_categories_is_allowed():
    bp.parse(
        "name: x\ncategories: [{name: A, channels: [{name: notes}]}, "
        "{name: B, channels: [{name: notes}]}]"
    )


def test_topic_with_emoji_is_dropped_with_a_note():
    out = bp.compile_plan(
        bp.parse('name: x\nchannels: [{name: news, topic: "Big news \U0001f389"}]'),
        tb.snapshot(),
    )
    assert "topic" not in out.actions[0]
    assert any("topic left out" in n for n in out.notes)
    assert cb.plan_problem(out.actions) is None


async def test_gated_source_note_reaches_the_dry_run(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x")
    text = (
        "# Note: this server hides channels from @everyone server-wide; roles see channels "
        "through their own permissions, which a copy leaves out.\nname: x\n"
        "channels: [{name: fresh}]"
    )
    await cog.deliver(m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": text})
    assert "hides channels from @everyone server-wide" in "\n".join(x for x, _ in m.replies)


def test_emoji_role_in_private_to_is_left_out_with_a_note():
    text = 'name: x\nchannels: [{name: s, private_to: ["\U0001f525 Crew"]}]'
    out = bp.compile_plan(bp.parse(text), tb.snapshot())
    assert out.actions[0]["private"] is True and "private_to_roles" not in out.actions[0]
    assert any("left out" in n for n in out.notes)
