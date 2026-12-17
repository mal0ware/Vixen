"""Parsing what a headless Claude call returned into a reply and plan actions."""

from __future__ import annotations

import json
from typing import Any


def normalise_plan(data: Any) -> dict[str, Any]:
    """Whatever Claude returned, as {"reply": str, "guild": str|None, "actions": [dict]}."""
    if not isinstance(data, dict):
        return {"reply": str(data), "actions": []}
    plan = data.get("structured_output")
    if not isinstance(plan, dict):
        result = data.get("result", "")
        try:
            plan = json.loads(result) if isinstance(result, str) else result
        except ValueError:
            plan = None
        if not isinstance(plan, dict):
            plan = {"reply": str(result or "")}
    actions = plan.get("actions")
    return {
        "reply": str(plan.get("reply") or ""),
        "guild": str(plan["guild"]) if plan.get("guild") else None,
        "blueprint": str(plan["blueprint"]) if plan.get("blueprint") else None,
        # A step that isn't an object is kept as a bad op, so the whole plan is refused
        # instead of quietly trimmed.
        "actions": [x if isinstance(x, dict) else {"op": "(not a step)"} for x in actions]
        if isinstance(actions, list)
        else [],
    }
