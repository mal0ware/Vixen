"""Review round 4 of the bridge (V2/V4) and blueprints through the bridge (V5)."""

import sys
from types import SimpleNamespace

import discord
import pytest

sys.path.insert(0, ".")
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER


# ---------------------------------------------------------------- V2


async def test_role_that_sees_a_private_channel_cannot_be_given(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    staff = g.channels[3]
    staff.overwrites[g.default_role] = discord.PermissionOverwrite(view_channel=False)
    staff.overwrites[t.role_named(g, "Member")] = discord.PermissionOverwrite(view_channel=True)
    out = await t.run(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    assert "FAILED" in out[0] and "private channel" in out[0]


@pytest.mark.parametrize("role", ["Vixen", "Above Vixen"])
async def test_private_to_roles_are_checked(tmp_path, role):
    cog = t.make_cog(tmp_path)
    out = await t.run(
        cog, [{"op": "create_text_channel", "name": "secret", "private_to_roles": [role]}]
    )
    assert "FAILED" in out[0]


@pytest.mark.parametrize("name", ["rules", "welcome", "mod-updates"])
async def test_no_posting_in_key_channels(tmp_path, name):
    cog = t.make_cog(tmp_path)
    out = await t.run(cog, [{"op": "send_message", "channel": name, "content": "hi"}])
    assert "FAILED" in out[0]


def test_non_dict_steps_refuse_the_whole_plan():
    good = {"op": "create_category", "name": "x"}
    plan = cb.normalise_plan({"structured_output": {"reply": "ok", "actions": [good, "y"]}})
    assert "(not a step)" in cb.plan_problem(plan["actions"])


async def test_journal_stays_out_of_public_prompts(tmp_path):
    cog = t.make_cog(tmp_path)
    del cog.ask_claude
    g = cog.bot.guilds[0]
    g.member_count, g.by_category = 1, lambda: []
    asked = []

    async def journal_context(guilds):
        asked.append(1)
        return "Journal: secret-channel 40 messages"

    cog.journal_context = journal_context
    seen = {}

    async def fake_run(system, text, session_key, tools="", gen=None):
        seen["system"] = system
        return {"structured_output": {"reply": "hi"}}

    cog.run_claude = fake_run
    await cb.ClaudeBridge.ask_claude(cog, t.FakeMessage(OWNER, "x", guild=g), "x")
    assert "secret-channel" not in seen["system"] and asked == []
    await cb.ClaudeBridge.ask_claude(cog, t.FakeMessage(OWNER, "x"), "x")
    assert "secret-channel" in seen["system"]


# ---------------------------------------------------------------- V4 undo


async def test_stale_undo_cannot_run_after_a_newer_plan(tmp_path):
    cog = t.make_cog(tmp_path)
    await tu.applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    old = cog.undo_plan(MANAGED)
    await tu.applied(cog, [{"op": "send_message", "channel": "general", "content": "x"}])
    out = await cog.apply(old)
    assert out[0].startswith("Not applied") and "newer" in out[0]


async def test_an_undo_runs_once(tmp_path):
    cog = t.make_cog(tmp_path)
    await tu.applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    a, b = cog.undo_plan(MANAGED), cog.undo_plan(MANAGED)
    assert (await cog.apply(a))[0].startswith("1. ok")
    assert (await cog.apply(b))[0].startswith("Not applied")


async def test_delete_only_plan_clears_the_older_undo(tmp_path):
    cog = t.make_cog(tmp_path)
    await tu.applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    _, _out = await tu.applied(cog, [{"op": "delete_channel", "channel": "general"}])
    assert cog.undo_plan(MANAGED) is None


async def test_undo_button_is_bound_to_its_own_plan(tmp_path):
    cog = t.make_cog(tmp_path)
    await tu.applied(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    tok = cog.undo[MANAGED][3]
    view = cb.UndoView(cog, MANAGED, tok)
    await tu.applied(cog, [{"op": "send_message", "channel": "general", "content": "x"}])
    i = t.fake_interaction(OWNER)
    await view.undo.callback(i)
    assert "Nothing to undo" in i.response.sent[-1][1]


async def test_no_op_role_changes_leave_nothing_to_undo(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    member = t.role_named(g, "Member")
    g.members[0].roles = [member]
    pinned = [await cog.pin(g, {"op": "add_member_role", "member": "5", "role": "Member"})]
    assert "already have it" in cog.describe(pinned[0])
    out = await cog.apply(cb.Pending(MANAGED, pinned, generation=cog.generation))
    assert "already had it" in out[0] and cog.undo_plan(MANAGED) is None


async def test_undo_leaves_fields_changed_since_alone(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    r = t.role_named(g, "Member")
    await tu.applied(cog, [{"op": "edit_role", "role": "Member", "name": "Members", "hoist": True}])
    r.name = "Renamed by a mod"  # changed by hand afterwards
    _, out = await tu.undo(cog)
    assert out[0].startswith("1. ok") and "name alone" in out[0]
    assert r.name == "Renamed by a mod" and r.hoist is False


async def test_undo_of_an_overwrite_changed_since_is_refused(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    member = t.role_named(g, "Member")
    await tu.applied(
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
    g.channels[3].overwrites[member] = discord.PermissionOverwrite(embed_links=False)
    _, out = await tu.undo(cog)
    assert "FAILED" in out[0] and "changed since" in out[0]


async def test_undo_plan_reads_well(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    tu.wire_creation(g)
    await tu.applied(
        cog,
        [
            {"op": "create_category", "name": "Proj"},
            {"op": "edit_role", "role": "Member", "grant": ["attach_files"]},
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "Member",
                "deny": ["embed_links"],
            },
        ],
    )
    p = cog.undo_plan(MANAGED)
    text = "\n".join(cog.describe(a) for a in p.actions)
    assert "for good" in text and "permissions -attach" in text.replace("\\", "")
    assert "embed_links: deny to inherit" in text.replace("\\", "")
    assert "_before" not in text and "1024" not in text


async def test_empty_overwrite_is_removed_on_undo(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    member = t.role_named(g, "Member")
    await tu.applied(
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
    await tu.undo(cog)
    assert member not in g.channels[3].overwrites


# ---------------------------------------------------------------- V5 blueprints


BP = """
name: Study group
roles:
  - {name: Tutors, color: "#3FB950"}
categories:
  - name: Tutoring
    private_to: [Tutors]
    channels:
      - {name: tutor-chat}
      - {name: notices, read_only: true}
"""


async def blueprint_plan(cog, text):
    m = t.FakeMessage(OWNER, "!blueprint")  # blueprints run in a DM
    await cog.deliver(
        m, {"reply": "Blueprint", "guild": "Mal's server", "actions": [], "blueprint": text}
    )
    return m


async def test_blueprint_dry_run_shows_a_plan_with_forward_references(tmp_path):
    cog = t.make_cog(tmp_path)
    m = await blueprint_plan(cog, BP)
    text, kw = m.replies[-1]
    assert "dry run" in text and isinstance(kw["view"], cb.ApproveView)
    shown = text.replace("\\", "")
    assert "Tutors [made in step 1]" in shown and "Tutoring [made in step 2]" in shown
    assert "notices [made in step 4]" in shown


async def test_blueprint_applies_in_order_with_real_ids(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    tu.wire_creation(g)
    me = t.FakeMember(999, "vixen")  # hashable, like discord.Member
    me.top_role = g.me.top_role
    g.me = me
    made = {}

    async def create_category(name, **kw):
        c = t.FakeChannel(name, 800)
        c.overwrites = dict(kw.get("overwrites") or {})
        made["category"] = (c, kw)
        g.channels.append(c)
        g.categories = [c]
        return c

    g.create_category = create_category
    m = await blueprint_plan(cog, BP)
    view = m.replies[-1][1]["view"]
    out = await cog.apply(view.pending)
    assert all(x.startswith(f"{i}. ok") for i, x in enumerate(out, 1)), out
    tutors = t.role_named(g, "Tutors")
    _cat, kw = made["category"]
    assert kw["overwrites"][tutors].view_channel is True
    assert kw["overwrites"][g.default_role].view_channel is False
    notices = next(c for c in g.channels if c.name == "notices")
    assert notices.overwrites[g.default_role].send_messages is False


async def test_blueprint_refuses_powers_and_bad_yaml(tmp_path):
    cog = t.make_cog(tmp_path)
    m = await blueprint_plan(cog, "name: x\nroles: [{name: Boss, permissions: [administrator]}]")
    text = m.replies[-1][0]
    assert "administrator left out" in text  # powers are dropped and named, never granted
    assert "permissions=" not in text
    m = await blueprint_plan(cog, "name: [oops")
    assert "Blueprint refused" in m.replies[-1][0]


async def test_blueprint_against_unmanaged_server_is_refused(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "!blueprint")
    await cog.deliver(
        m, {"reply": "Blueprint", "guild": "Other place", "actions": [], "blueprint": BP}
    )
    assert "managed list" in m.replies[-1][0]


async def test_nothing_to_add(tmp_path):
    cog = t.make_cog(tmp_path)
    m = await blueprint_plan(cog, "name: x\nchannels: [{name: general}]")
    assert "Nothing to add" in m.replies[-1][0]


async def test_long_plans_are_shown_in_parts_before_the_buttons(tmp_path):
    cog = t.make_cog(tmp_path)
    chans = "".join(f"  - {{name: channel-number-{i:02d}, topic: {'t' * 60}}}\n" for i in range(40))
    m = await blueprint_plan(cog, "name: big\nchannels:\n" + chans)
    assert len(m.replies) >= 2
    assert all("view" not in kw for _, kw in m.replies[:-1])
    assert isinstance(m.replies[-1][1]["view"], cb.ApproveView)
    assert all(len(text) <= 2000 for text, _ in m.replies)
    shown = "\n".join(text for text, _ in m.replies)
    assert all(f"channel-number-{i:02d}" in shown for i in range(40))


def test_split_plan_only_between_lines():
    parts = cb.split_plan("a" * 1500 + "\n" + "b" * 1500)
    assert parts == ["a" * 1500, "b" * 1500]
    assert cb.split_plan("x" * 2001) is None


async def test_blueprint_command_is_owner_only_and_exports_by_dm(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.member_count = 1
    dms, public = [], []

    async def dm(text, **kw):
        dms.append((text, kw))

    async def reply(text, **kw):
        public.append(text)

    def ctx(author):
        return SimpleNamespace(
            author=SimpleNamespace(id=author, send=dm),
            guild=g,
            message=t.FakeMessage(author, "!blueprint export", guild=g),
            reply=reply,
        )

    await cb.ClaudeBridge.blueprint_cmd.callback(cog, ctx(t.STRANGER), arg="export")
    assert dms == [] and public == []
    await cb.ClaudeBridge.blueprint_cmd.callback(cog, ctx(OWNER), arg="export")
    assert public == ["Sent to your DMs."] and dms[0][1]["file"].filename == "blueprint.yaml"
