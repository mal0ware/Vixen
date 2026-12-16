"""Server blueprints: parse, compare with a live server, compile to plan steps, export."""

import pytest

from vixen.services import blueprint as bp

GOOD = """
name: Study group
roles:
  - {name: Staff, color: "#3FB950", hoist: true}
  - {name: Member, permissions: [send_messages, attach_files]}
categories:
  - name: Info
    channels:
      - {name: rules, topic: Read me first, read_only: true}
  - name: Staff room
    private_to: [Staff]
    channels:
      - {name: staff-chat}
      - {name: staff-voice, type: voice}
channels:
  - {name: general}
"""


def snapshot(roles=None, channels=None):
    base_roles = {
        "1": {
            "name": "@everyone",
            "position": 0,
            "color": "#000000",
            "hoist": False,
            "mentionable": False,
            "managed": False,
            "perms": ["read_messages"],
        },
    }
    base_roles.update(roles or {})
    return {
        "guild_id": 9,
        "name": "Mal's server",
        "member_count": 3,
        "roles": base_roles,
        "channels": channels or {},
    }


def ch(name, kind="text", category=None, position=0, topic=None, overwrites=None):
    return {
        "name": name,
        "type": kind,
        "category": category,
        "position": position,
        "topic": topic,
        "overwrites": overwrites or {},
    }


# ---------------------------------------------------------------- parsing


def test_parse_reads_everything():
    b = bp.parse(GOOD)
    assert b.name == "Study group" and [r.name for r in b.roles] == ["Staff", "Member"]
    assert b.categories[1].private_to == ["Staff"]
    assert b.categories[1].channels[1].type == "voice"
    assert b.categories[0].channels[0].read_only is True


@pytest.mark.parametrize(
    "text,why",
    [
        ("name: x\nroles: [{name: A, admin: true}]", "unknown key"),
        ("name: x\nwebhooks: []", "unknown key"),
        ("roles: []", "name"),
        ("name: x\nroles: [{name: A, hoist: 'yes'}]", "true or false"),
        ("name: x\nchannels: [{name: v, type: stage}]", "text or voice"),
        ("name: x\nchannels: [{name: v, type: voice, topic: t}]", "no topic"),
        ("name: x\nroles: [{name: A}, {name: a}]", "listed twice"),
        ("name: x\nchannels: [{name: g}, {name: G}]", "listed twice"),
        ("name: x\nroles: [{name: A, permissions: send_messages}]", "list of names"),
        ("- just a list", "mapping"),
        ("name: !!python/object/apply:os.system [echo hi]", "YAML"),
        ("name: [unclosed", "YAML"),
    ],
)
def test_parse_refuses_bad_blueprints(text, why):
    with pytest.raises(bp.BlueprintError, match=why):
        bp.parse(text)


def test_size_and_count_limits():
    with pytest.raises(bp.BlueprintError, match="larger"):
        bp.parse("name: x\n# " + "a" * bp.MAX_BYTES)
    many = "name: x\nchannels:\n" + "".join(
        f"  - {{name: c{i}}}\n" for i in range(bp.MAX_CHANNELS + 1)
    )
    with pytest.raises(bp.BlueprintError, match="channels"):
        bp.parse(many)
    long_name = "name: " + "x" * (bp.MAX_NAME + 1)
    with pytest.raises(bp.BlueprintError, match="longer"):
        bp.parse(long_name)


# ---------------------------------------------------------------- compiling


def test_compile_on_an_empty_server_creates_everything_in_order():
    out = bp.compile_plan(bp.parse(GOOD), snapshot())
    ops = [(a["op"], a.get("name") or a.get("channel")) for a in out.actions]
    assert ops == [
        ("create_role", "Staff"),
        ("create_role", "Member"),
        ("create_category", "Info"),
        ("create_text_channel", "rules"),
        ("set_channel_permissions", "rules"),
        ("create_category", "Staff room"),
        ("create_text_channel", "staff-chat"),
        ("create_voice_channel", "staff-voice"),
        ("create_text_channel", "general"),
    ]
    staff = out.actions[0]
    assert staff == {"op": "create_role", "name": "Staff", "color": "#3FB950", "hoist": True}
    assert out.actions[5]["private_to_roles"] == ["Staff"]
    assert out.actions[4]["deny"] == ["send_messages"] and out.actions[4]["target"] == "@everyone"
    assert out.notes == [
        "#staff-chat is private like its category Staff room",
        "#staff-voice is private like its category Staff room",
        "new roles are added near the bottom of the role list; drag them if order matters",
    ]


def test_compile_only_adds_what_is_missing_and_never_edits():
    snap = snapshot(
        roles={
            "2": {
                "name": "member",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": ["send_messages"],
            }
        },
        channels={
            "10": ch("Info", "category"),
            "11": ch("rules", category="10"),
            "12": ch("general"),
        },
    )
    out = bp.compile_plan(bp.parse(GOOD), snap)
    names = [a.get("name") for a in out.actions]
    assert "Member" not in names and "Info" not in names and "rules" not in names
    assert "general" not in names
    assert all(a["op"].startswith(("create_", "set_channel")) for a in out.actions)
    assert any("attach_files" in n for n in out.notes)
    assert any("#rules already exists" in n for n in out.notes)


def test_compile_refuses_unknown_private_roles():
    text = "name: x\ncategories: [{name: Secret, private_to: [Ghosts]}]"
    with pytest.raises(bp.BlueprintError, match="Ghosts"):
        bp.compile_plan(bp.parse(text), snapshot())


def test_existing_roles_can_be_named_in_private_to():
    snap = snapshot(
        roles={
            "2": {
                "name": "Mods",
                "position": 1,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": False,
                "perms": [],
            }
        }
    )
    out = bp.compile_plan(bp.parse("name: x\ncategories: [{name: S, private_to: [mods]}]"), snap)
    assert out.actions == [
        {"op": "create_category", "name": "S", "private": True, "private_to_roles": ["mods"]}
    ]


def test_private_voice_channels_are_supported():
    text = (
        "name: x\nroles: [{name: Staff}]\nchannels: [{name: v, type: voice, private_to: [Staff]}]"
    )
    out = bp.compile_plan(bp.parse(text), snapshot())
    assert out.actions[1] == {
        "op": "create_voice_channel",
        "name": "v",
        "private": True,
        "private_to_roles": ["Staff"],
    }


# ---------------------------------------------------------------- exporting


def test_export_round_trips_through_parse_and_compile():
    snap = snapshot(
        roles={
            "2": {
                "name": "Staff",
                "position": 2,
                "color": "#3fb950",
                "hoist": True,
                "mentionable": False,
                "managed": False,
                "perms": [],
            },
            "3": {
                "name": "Vixen",
                "position": 3,
                "color": "#000000",
                "hoist": False,
                "mentionable": False,
                "managed": True,
                "perms": ["administrator"],
            },
        },
        channels={
            "10": ch(
                "Staff room",
                "category",
                position=0,
                overwrites={
                    "role:1": {"allow": [], "deny": ["read_messages"]},
                    "role:2": {"allow": ["read_messages"], "deny": []},
                },
            ),
            "11": ch("staff-chat", category="10", position=1),
            "12": ch(
                "news",
                position=2,
                topic="Updates",
                overwrites={"role:1": {"allow": [], "deny": ["send_messages"]}},
            ),
            "13": ch("hangout", "voice", position=3),
        },
    )
    text = bp.export(snap)
    b = bp.parse(text)
    assert [r.name for r in b.roles] == ["Staff"]  # managed bot roles are left out
    assert b.categories[0].private_to == ["Staff"]
    news = next(c for c in b.channels if c.name == "news")
    assert news.read_only and news.topic == "Updates"
    assert next(c for c in b.channels if c.name == "hangout").type == "voice"
    # applying the export to the same server adds nothing
    assert bp.compile_plan(b, snap).actions == []
    # and to an empty server rebuilds it
    rebuilt = bp.compile_plan(b, snapshot()).actions
    assert [a["op"] for a in rebuilt][:2] == ["create_role", "create_category"]
