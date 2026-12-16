"""Review round 21: role denies are copied exactly and never given back."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
import tests.unit.test_round16 as r16
from vixen.services import blueprint as bp

cb = t.cb


def role(name, pos, perms=()):
    return {
        "name": name,
        "position": pos,
        "color": "#000000",
        "hoist": False,
        "mentionable": False,
        "managed": False,
        "perms": list(perms),
    }


def test_staff_plus_muted_on_a_private_channel_stays_muted():
    src = tb.snapshot(
        roles={"2": role("Staff", 3, ["send_messages"]), "3": role("Muted", 2)},
        channels={
            "11": tb.ch(
                "staff-chat",
                overwrites={
                    "role:1": {"allow": [], "deny": ["read_messages"]},
                    "role:2": {"allow": ["read_messages"], "deny": []},
                    "role:3": {"allow": [], "deny": ["send_messages", "add_reactions"]},
                },
            )
        },
    )
    src["roles"]["1"]["perms"] = [p for p in r16.FULL if p != "send_messages"]
    out = bp.compile_plan(bp.parse(bp.export(src)), r16.target())
    muted = [a for a in out.actions if a.get("target") == "Muted"]
    assert muted and set(muted[0]["deny"]) == {"send_messages", "add_reactions"}
    # Staff gets Send back (the target's @everyone has it, the source's doesn't)...
    staff = [a for a in out.actions if a.get("target") == "Staff"]
    assert any("send_messages" in a.get("allow", []) for a in staff)
    # ...but Muted, which is denied Send here, never gets an allow for it.
    assert not any("send_messages" in a.get("allow", []) for a in muted)


def test_a_role_denied_a_permission_is_not_given_it_back():
    text = (
        "name: x\neveryone_lacks: [send_messages]\n"
        "roles: [{name: Verified, permissions: [send_messages]}]\n"
        "channels: [{name: quiet, deny_roles: {Verified: [send_messages]}}]"
    )
    out = bp.compile_plan(bp.parse(text), r16.target())
    verified = [a for a in out.actions if a.get("target") == "Verified"]
    assert verified == [
        {
            "op": "set_channel_permissions",
            "channel": "quiet",
            "ref_step": 2,
            "target": "Verified",
            "deny": ["send_messages"],
        }
    ]


def test_bot_role_denies_still_fail_closed():
    src = tb.snapshot(
        roles={"2": {**role("MEE6", 5), "managed": True}},
        channels={
            "11": tb.ch("x", overwrites={"role:2": {"allow": [], "deny": ["send_messages"]}})
        },
    )
    ch = bp.parse(bp.export(src)).channels[0]
    assert ch.private and ch.private_to == [] and not ch.deny_roles


def test_deny_roles_names_are_checked():
    import pytest

    with pytest.raises(bp.BlueprintError, match="unknown permission"):
        bp.parse("name: x\nchannels: [{name: a, deny_roles: {Muted: [send_mesages]}}]")
    with pytest.raises(bp.BlueprintError, match="must map"):
        bp.parse("name: x\nchannels: [{name: a, deny_roles: [Muted]}]")
