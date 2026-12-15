"""Colour roles: a fixed palette, one colour per member, picked from buttons.

The picker is a message with an embed and one button per colour. Each
button's custom_id is `vixen:color:<role_id>` (or `vixen:color:clear`), so the
bot can handle a press after any restart without storing state: the role is
in the ID. Buttons carry text labels only, so no emoji are needed, unlike
reaction roles.

Pure logic lives here so it can be tested without Discord; the cog and the
REST setup script only apply what these functions decide.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

CUSTOM_ID_PREFIX = "vixen:color:"
CLEAR_ID = CUSTOM_ID_PREFIX + "clear"
MAX_BUTTONS = 25  # 5 rows x 5 buttons


@dataclass(frozen=True)
class Colour:
    name: str  # role name, e.g. "Color: Azure"
    label: str  # button text, e.g. "Azure"
    hex: str  # "#58A6FF"

    @property
    def value(self) -> int:
        return int(self.hex.lstrip("#"), 16)


ROLE_PREFIX = "Color: "

# A dark-theme palette that reads well on Discord's dark and light modes.
PALETTE: tuple[Colour, ...] = tuple(
    Colour(ROLE_PREFIX + label, label, hx)
    for label, hx in (
        ("Azure", "#58A6FF"),
        ("Cyan", "#39C5CF"),
        ("Teal", "#2EA899"),
        ("Green", "#3FB950"),
        ("Lime", "#9BD35A"),
        ("Amber", "#D29922"),
        ("Orange", "#F0883E"),
        ("Coral", "#F47067"),
        ("Rose", "#E5739C"),
        ("Violet", "#A371F7"),
        ("Indigo", "#6E7CF2"),
        ("Silver", "#C9D1D9"),
    )
)


def custom_id_for(role_id: int) -> str:
    return f"{CUSTOM_ID_PREFIX}{role_id}"


def parse_custom_id(custom_id: str) -> int | str | None:
    """Return the role ID in a picker button's custom_id, "clear", or None if not ours."""
    if not custom_id.startswith(CUSTOM_ID_PREFIX):
        return None
    rest = custom_id[len(CUSTOM_ID_PREFIX) :]
    if rest == "clear":
        return "clear"
    return int(rest) if rest.isdigit() else None


def is_colour_role(name: str) -> bool:
    return name.startswith(ROLE_PREFIX)


def plan_change(
    member_role_ids: Iterable[int],
    colour_role_ids: Iterable[int],
    chosen: int | str,
) -> tuple[set[int], set[int]]:
    """Decide which roles to add and remove when a member presses a button.

    Picking a colour removes every other colour role. Picking the colour the
    member already has removes it (a toggle). "clear" removes them all.
    """
    have = set(member_role_ids)
    colours = set(colour_role_ids)
    current = have & colours
    if chosen == "clear":
        return set(), current
    if not isinstance(chosen, int) or chosen not in colours:
        raise ValueError("not a colour role")
    if chosen in current:
        return set(), {chosen}
    return {chosen}, current - {chosen}


def button_rows(roles: list[tuple[int, str]]) -> list[dict[str, Any]]:
    """Raw API component rows for the picker: colour buttons, then a Clear button.

    `roles` is [(role_id, label)], in display order.
    """
    if len(roles) + 1 > MAX_BUTTONS:
        raise ValueError(f"at most {MAX_BUTTONS - 1} colours fit on one message")
    buttons: list[dict[str, Any]] = [
        {"type": 2, "style": 2, "label": label, "custom_id": custom_id_for(rid)}
        for rid, label in roles
    ]
    buttons.append({"type": 2, "style": 4, "label": "Clear colour", "custom_id": CLEAR_ID})
    return [{"type": 1, "components": buttons[i : i + 5]} for i in range(0, len(buttons), 5)]


def swatch_lines(roles: list[tuple[int, str]]) -> str:
    """Text listing each colour as a role mention, which Discord shows in that colour."""
    return "\n".join(f"<@&{rid}>  {label}" for rid, label in roles)
