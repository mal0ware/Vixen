"""Review round 24: roles that share a name are merged on the strict side in export."""

import sys

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
from vixen.services import blueprint as bp


def role(name, pos):
    return {
        "name": name,
        "position": pos,
        "color": "#000000",
        "hoist": False,
        "mentionable": False,
        "managed": False,
        "perms": [],
    }


def test_a_name_only_sees_a_private_channel_if_every_role_with_it_could():
    snap = tb.snapshot(
        roles={"2": role("Mods", 1), "3": role("mods", 3)},
        channels={
            "11": tb.ch(
                "mod-log",
                overwrites={
                    "role:1": {"allow": [], "deny": ["read_messages"]},
                    "role:2": {"allow": ["read_messages"], "deny": []},
                },
            )
        },
    )
    text = bp.export(snap)
    ch = bp.parse(text).channels[0]
    assert ch.private and ch.private_to == []
    assert "another role named Mods can't see it" in text


def test_denies_of_same_named_roles_are_merged():
    snap = tb.snapshot(
        roles={"2": role("Muted", 1), "3": role("Muted", 2)},
        channels={
            "11": tb.ch(
                "general",
                overwrites={
                    "role:2": {"allow": [], "deny": ["send_messages"]},
                    "role:3": {"allow": [], "deny": ["add_reactions"]},
                },
            )
        },
    )
    ch = bp.parse(bp.export(snap)).channels[0]
    assert ch.deny_roles == {"Muted": ["add_reactions", "send_messages"]}
