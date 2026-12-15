"""Leveling: XP per message with a cooldown, a level curve, and role rewards.

The curve is the one most members already know from MEE6: going from level L
to L+1 costs 5*L^2 + 50*L + 100 XP. A message earns 15 to 25 XP, at most once
per `COOLDOWN_S` per member, so spamming earns nothing extra.

Offline behaviour: XP comes only from messages Vixen sees. While it's offline
nobody earns XP and nothing needs catching up. Role rewards are recomputed from
the stored level whenever a member levels up or an admin runs a sync, so a
reward added later is still handed out.
"""

from __future__ import annotations

import random
from bisect import bisect_right
from collections.abc import Iterable

COOLDOWN_S = 60.0
XP_MIN, XP_MAX = 15, 25
MAX_LEVEL = 500


def xp_to_next(level: int) -> int:
    return 5 * level * level + 50 * level + 100


def total_xp_for_level(level: int) -> int:
    """Total XP needed to reach `level` from zero."""
    return sum(xp_to_next(i) for i in range(level))


_THRESHOLDS = [total_xp_for_level(i) for i in range(MAX_LEVEL + 1)]


def level_for_xp(xp: int) -> int:
    return max(0, bisect_right(_THRESHOLDS, max(0, xp)) - 1)


def progress(xp: int) -> tuple[int, int, int]:
    """(level, xp into this level, xp needed for the next level)."""
    lvl = level_for_xp(xp)
    return lvl, xp - _THRESHOLDS[lvl], xp_to_next(lvl)


def award(last_award_ts: float | None, now: float, rng: random.Random | None = None) -> int:
    """XP to grant for a message at `now`, or 0 inside the cooldown."""
    if last_award_ts is not None and now - last_award_ts < COOLDOWN_S:
        return 0
    return (rng or random).randint(XP_MIN, XP_MAX)


def rewards_for_level(level: int, rewards: dict[int, int]) -> set[int]:
    """Role IDs a member at `level` should hold, from {level: role_id}."""
    return {role for need, role in rewards.items() if level >= need}


def reward_changes(
    level: int, rewards: dict[int, int], held_role_ids: Iterable[int], stack: bool = True
) -> tuple[set[int], set[int]]:
    """(roles to add, roles to remove) to match the member's level.

    With `stack` False, a member keeps only the highest reward they qualify for.
    Roles that aren't rewards are never touched.
    """
    held = set(held_role_ids)
    reward_roles = set(rewards.values())
    want = rewards_for_level(level, rewards)
    if not stack and want:
        best = max((need for need in rewards if level >= need), default=None)
        want = {rewards[best]} if best is not None else set()
    return want - held, (held & reward_roles) - want


def bar(into: int, needed: int, width: int = 20) -> str:
    """Text progress bar with no emoji, like [########------------]."""
    filled = 0 if needed <= 0 else min(width, round(width * into / needed))
    return "[" + "#" * filled + "-" * (width - filled) + "]"
