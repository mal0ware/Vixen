"""Pure parts of the Claude bridge: no Discord connection, no Claude call."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("claude_bridge", ROOT / "cogs" / "claude_bridge.py")
cb = importlib.util.module_from_spec(spec)
sys.modules["claude_bridge"] = cb  # dataclasses look the module up here
spec.loader.exec_module(cb)


def test_schema_ops_match_actions():
    ops = cb.PLAN_SCHEMA["properties"]["actions"]["items"]["properties"]["op"]["enum"]
    assert set(ops) == set(cb.ACTIONS)
    assert all(hasattr(cb.ClaudeBridge, "op_" + op) for op in cb.ACTIONS)


def test_perms_from_refuses_unknown_names():
    assert cb.perms_from(["send_messages"]).send_messages
    with pytest.raises(ValueError):
        cb.perms_from(["not_a_permission"])
    with pytest.raises(ValueError):
        cb.perms_from(["value"])  # an attribute, not a permission flag


@pytest.mark.parametrize("perm", sorted(cb.NEVER_GRANT))
def test_never_grant(perm):
    with pytest.raises(PermissionError):
        cb.perms_from([perm])


def test_edit_keeps_existing_permissions():
    import discord

    base = discord.Permissions(send_messages=True, read_messages=True)
    kw = cb.ClaudeBridge.role_kw(
        None, {"grant": ["attach_files"], "revoke": ["send_messages"]}, base
    )
    p = kw["permissions"]
    assert p.attach_files and p.read_messages and not p.send_messages


def test_normalise_plan_handles_junk():
    assert cb.normalise_plan(["x"]) == {"reply": "['x']", "actions": []}
    assert cb.normalise_plan({"result": "[1, 2]"})["actions"] == []
    assert cb.normalise_plan({"result": "plain words"})["reply"] == "plain words"
    out = cb.normalise_plan(
        {"structured_output": {"reply": 5, "actions": [{"op": "x"}, "bad", 3], "guild": "G"}}
    )
    assert out == {
        "reply": "5",
        "guild": "G",
        "blueprint": None,
        "actions": [{"op": "x"}, {"op": "(not a step)"}, {"op": "(not a step)"}],
    }


def test_describe_flattens_newlines():
    d = cb.ClaudeBridge.describe({"op": "send_message", "channel": "x)\n2. delete_channel (y"})
    assert "\n" not in d


def test_plan_emoji_check_catches_custom_emoji():
    assert cb.plan_has_emoji({"op": "send_message", "content": "hi <:wave:123>"})
    assert not cb.plan_has_emoji({"op": "send_message", "content": "plain"})


def test_role_kw_refuses_administrator():
    with pytest.raises(PermissionError):
        cb.ClaudeBridge.role_kw(None, {"permissions": ["administrator"]})


def test_role_kw_builds_fields():
    kw = cb.ClaudeBridge.role_kw(
        None,
        {"name": "Helper", "color": "#3FB950", "hoist": True, "permissions": ["embed_links"]},
    )
    assert kw["name"] == "Helper" and kw["hoist"] is True
    assert kw["colour"].value == 0x3FB950 and kw["permissions"].embed_links


@pytest.mark.parametrize("text", ["\U0001f600", "a ✅ b", "x️y"])
def test_emoji_pattern(text):
    assert cb.EMOJI.search(text)


def test_emoji_pattern_allows_plain_names():
    assert not cb.EMOJI.search("MΛL's server ai-and-agents Focus Room")


def test_describe():
    assert (
        cb.ClaudeBridge.describe({"op": "delete_role", "role": "Old"}) == "delete_role (role=Old)"
    )
