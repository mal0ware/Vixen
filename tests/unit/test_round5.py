"""Review round 5: blueprint privacy and round trips, gated servers, long undo and results."""

import sys
from types import SimpleNamespace

import discord
import pytest

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_bridge_round4 as t4
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
from vixen.services import blueprint as bp

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER


# ---------------------------------------------------------------- blueprints


def test_export_keeps_member_only_channels_private():
    snap = tb.snapshot(
        channels={
            "11": tb.ch(
                "secret",
                overwrites={
                    "role:1": {"allow": [], "deny": ["read_messages"]},
                    "member:42": {"allow": ["read_messages"], "deny": []},
                },
            ),
        }
    )
    b = bp.parse(bp.export(snap))
    (secret,) = b.channels
    assert secret.private and secret.private_to == []
    (step,) = bp.compile_plan(b, tb.snapshot()).actions
    assert step["private"] is True


def test_export_of_a_gated_server_keeps_channels_private():
    snap = tb.snapshot(channels={"11": tb.ch("general")})
    snap["roles"]["1"]["perms"] = []  # @everyone can't see channels server-wide
    assert bp.parse(bp.export(snap)).channels[0].private


def test_round_trip_drops_powers_with_a_note():
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Member",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["create_instant_invite", "send_messages"],
            }
        }
    )
    b = bp.parse(bp.export(snap))
    out = bp.compile_plan(b, tb.snapshot(), grantable=cb.grantable)
    assert out.actions[0]["permissions"] == ["send_messages"]
    assert any("create_instant_invite left out" in n for n in out.notes)


def test_existing_public_category_makes_new_channels_private():
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Staff",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": [],
            }
        },
        channels={"10": tb.ch("Staff", "category")},
    )
    text = "name: x\ncategories: [{name: Staff, private_to: [Staff], channels: [{name: mod-chat}]}]"
    out = bp.compile_plan(bp.parse(text), snap)
    (step,) = out.actions
    assert step["private"] is True and step["private_to_roles"] == ["Staff"]
    assert step["own_permissions"] is True  # doesn't copy the public category's permissions
    assert any("get the blueprint's permissions" in n for n in out.notes)


def test_channel_names_compare_the_way_discord_stores_them():
    snap = tb.snapshot(channels={"11": tb.ch("rules-room")})
    out = bp.compile_plan(bp.parse("name: x\nchannels: [{name: Rules Room}]"), snap)
    assert out.actions == []
    with pytest.raises(bp.BlueprintError, match="twice"):
        bp.parse("name: x\nchannels: [{name: Rules Room}, {name: rules-room}]")


async def test_notes_are_shown_in_full_as_their_own_section(tmp_path):
    cog = t.make_cog(tmp_path)
    text = "name: x\nroles:\n" + "".join(
        f"  - {{name: R{i}, permissions: [administrator]}}\n" for i in range(12)
    )
    m = await t4.blueprint_plan(cog, text)
    shown = "\n".join(x for x, _ in m.replies)
    assert "Notes:" in shown and shown.count("administrator left out") == 12


async def test_both_steps_and_blueprint_are_refused(tmp_path):
    cog = t.make_cog(tmp_path)
    m = t.FakeMessage(OWNER, "x", guild=cog.bot.guilds[0])
    await cog.deliver(
        m,
        {
            "reply": "ok",
            "actions": [{"op": "create_category", "name": "a"}],
            "blueprint": "name: x",
        },
    )
    assert "both steps and a blueprint" in m.replies[-1][0]


async def test_export_with_closed_dms_says_so_publicly_without_the_layout(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.member_count = 1
    public = []

    async def closed(*a, **kw):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="x"), "closed")

    async def reply(text, **kw):
        public.append((text, kw))

    ctx = SimpleNamespace(
        author=SimpleNamespace(id=OWNER, send=closed),
        guild=g,
        message=t.FakeMessage(OWNER, "!blueprint export", guild=g),
        reply=reply,
    )
    await cb.ClaudeBridge.blueprint_cmd.callback(cog, ctx, arg="export")
    assert "DMs are closed" in public[0][0] and "file" not in public[0][1]


# ---------------------------------------------------------------- privacy routes


async def test_new_role_cannot_be_let_into_an_existing_private_channel(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    g.channels[3].overwrites[g.default_role] = discord.PermissionOverwrite(view_channel=False)
    m = t.FakeMessage(OWNER, "x", guild=g)
    await cog.deliver(
        m,
        {
            "reply": "ok",
            "actions": [
                {"op": "create_role", "name": "Spy"},
                {
                    "op": "set_channel_permissions",
                    "channel": "general",
                    "target": "Spy",
                    "allow": ["view_channel"],
                },
            ],
        },
    )
    text, kw = m.replies[-1]
    assert "Refused at step 2" in text and "private" in text and "view" not in kw


async def test_new_role_overwrite_on_existing_channel_has_a_real_preview(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    m = t.FakeMessage(OWNER, "x", guild=g)
    await cog.deliver(
        m,
        {
            "reply": "ok",
            "actions": [
                {"op": "create_role", "name": "Readers"},
                {
                    "op": "set_channel_permissions",
                    "channel": "general",
                    "target": "Readers",
                    "deny": ["send_messages"],
                },
            ],
        },
    )
    assert "send\\_messages: inherit to deny" in m.replies[-1][0]


def gate(g):
    g.default_role.permissions = discord.Permissions(send_messages=True)  # no view_channel


async def test_gated_server_channels_count_as_private(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    gate(g)
    out = await t.run(
        cog,
        [
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "Member",
                "allow": ["view_channel"],
            }
        ],
    )
    assert "FAILED" in out[0] and "private" in out[0]


@pytest.mark.parametrize(
    "a",
    [
        {"op": "create_role", "name": "Fresh", "permissions": ["view_channel"]},
        {"op": "edit_role", "role": "Member", "grant": ["read_messages"]},
    ],
)
async def test_gated_server_view_grants_are_refused(tmp_path, a):
    cog = t.make_cog(tmp_path)
    gate(cog.bot.guilds[0])
    out = await t.run(cog, [a])
    assert "FAILED" in out[0] and "server-wide" in out[0]


# ---------------------------------------------------------------- long results and undo


async def test_long_results_come_in_parts_with_failures_first(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    tu.wire_creation(g)
    steps = [
        {"op": "create_category", "name": f"category-with-a-long-name-{i:02d}"} for i in range(19)
    ]
    steps.append({"op": "delete_channel", "channel": "general"})
    pinned = [await cog.pin(g, a) for a in steps]
    g.channels.remove(g.channels[3])  # general vanishes before Approve: step 20 fails
    view = cb.ApproveView(cog, cb.Pending(MANAGED, pinned, generation=cog.generation))
    i = t.fake_interaction(OWNER)
    i.followup.sent.clear()
    await view.approve.callback(i)
    texts = [x[1] for x in i.followup.sent]
    assert texts[0].startswith("Done:\n19 done, 1 failed") or texts[0].startswith(
        "19 done, 1 failed"
    )
    assert "20. FAILED" in texts[0]
    assert all(len(x) <= 2000 for x in texts)


async def test_long_undo_plans_are_shown_in_parts(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    tu.wire_creation(g)
    names = [f"a-fairly-long-category-name-number-{i:02d}" for i in range(40)]
    await tu.applied(cog, [{"op": "create_category", "name": n} for n in names])
    tok = cog.undo[MANAGED][3]
    i = t.fake_interaction(OWNER)
    await cb.UndoView(cog, MANAGED, tok).undo.callback(i)
    sent = [x for x in i.response.sent + i.followup.sent if x[0] in ("send", "followup")]
    assert len(sent) >= 2
    assert isinstance(sent[-1][2]["view"], cb.ApproveView)
    assert all("view" not in x[2] for x in sent[:-1])
    shown = "\n".join(x[1] for x in sent)
    assert all(n in shown.replace("\\", "") for n in names)
