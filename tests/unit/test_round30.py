"""Review round 30: roles above Vixen don't sink a copy; gated sources copy exactly."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
OWNER = t.OWNER


async def dry_run(cog, text):
    m = t.FakeMessage(OWNER, "x")
    await cog.deliver(m, {"reply": "bp", "actions": [], "guild": "Mal's server", "blueprint": text})
    return m


async def test_private_to_a_role_above_vixen_still_reaches_approve(tmp_path):
    cog = t.make_cog(tmp_path)  # the fake server has Admin and "Above Vixen" above Vixen
    for text in (
        "name: x\nchannels: [{name: staff-room, private_to: [Admin]}]",
        "name: x\ncategories: [{name: Staff, private_to: [Admin, Helper], channels: [{name: a}]}]",
        "name: x\nchannels: [{name: b, private_to: [Above Vixen, Helper]}]",
    ):
        m = await dry_run(cog, text)
        assert isinstance(m.replies[-1][1].get("view"), cb.ApproveView), m.replies[-1][0]
        assert "isn't given View" in "\n".join(x for x, _ in m.replies)


async def test_category_hiding_from_a_role_above_vixen_is_skipped(tmp_path):
    cog = t.make_cog(tmp_path)
    m = await dry_run(
        cog, "name: x\ncategories: [{name: Ops, hidden_from: [Admin], channels: [{name: a}]}]"
    )
    text = "\n".join(x for x, _ in m.replies)
    assert "category Ops and its channels skipped" in text


def test_gated_source_gives_roles_their_server_wide_view():
    snap = tb.snapshot(
        roles={
            "2": {
                "name": "Reader",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["read_messages"],
            },
            "3": {
                "name": "Muted",
                "position": 2,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["read_messages"],
            },
        },
        channels={
            "11": tb.ch("general"),
            "12": tb.ch(
                "quiet", position=1, overwrites={"role:3": {"allow": [], "deny": ["read_messages"]}}
            ),
        },
    )
    snap["roles"]["1"]["perms"] = []  # gated
    b = bp.parse(bp.export(snap))
    general, quiet = b.channels
    assert general.private and sorted(general.private_to) == ["Muted", "Reader"]
    assert quiet.private_to == ["Reader"] and quiet.hidden_from == ["Muted"]


def test_voice_names_keep_their_case():
    snap = tb.snapshot(channels={"13": tb.ch("lounge", "voice")})
    out = bp.compile_plan(bp.parse("name: x\nchannels: [{name: Lounge, type: voice}]"), snap)
    assert out.actions == []  # same name ignoring case: already there
    out = bp.compile_plan(
        bp.parse("name: x\nchannels: [{name: Game Room, type: voice}]"),
        tb.snapshot(channels={"13": tb.ch("game-room", "voice")}),
    )
    assert out.actions and out.actions[0]["name"] == "Game Room"
