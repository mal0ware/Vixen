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


def test_perms_from_ignores_unknown_names():
    p = cb.perms_from(["send_messages", "not_a_permission"])
    assert p.send_messages and not p.administrator


def test_role_kw_refuses_administrator():
    with pytest.raises(PermissionError):
        cb.ClaudeBridge.role_kw(None, {"permissions": ["administrator"]})


def test_role_kw_builds_fields():
    kw = cb.ClaudeBridge.role_kw(
        None,
        {"name": "Helper", "color": "#3FB950", "hoist": True, "permissions": ["manage_messages"]},
    )
    assert kw["name"] == "Helper" and kw["hoist"] is True
    assert kw["colour"].value == 0x3FB950 and kw["permissions"].manage_messages


@pytest.mark.parametrize("text", ["\U0001f600", "a ✅ b", "x️y"])
def test_emoji_pattern(text):
    assert cb.EMOJI.search(text)


def test_emoji_pattern_allows_plain_names():
    assert not cb.EMOJI.search("MΛL's server ai-and-agents Focus Room")


def test_describe():
    assert (
        cb.ClaudeBridge.describe({"op": "delete_role", "role": "Old"}) == "delete_role (role=Old)"
    )
