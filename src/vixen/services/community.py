"""Welcome messages, mod-log entries and ticket helpers: text and embed payloads only.

Everything returns plain dicts in Discord's API shape, so the cogs and the REST
scripts share them and tests need no Discord connection.
"""

from __future__ import annotations

import re
from datetime import datetime

from vixen.services.embeds import has_emoji

COLOURS = {
    "info": 0x58A6FF,
    "ok": 0x3FB950,
    "warn": 0xD29922,
    "bad": 0xF47067,
    "muted": 0x8B949E,
}

WELCOME_DEFAULT = (
    "Welcome to {server}, {mention}. You are member {count}.\n\n"
    "Start with #rules, then say hello in #introductions."
)
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
PLACEHOLDERS = ("user", "mention", "server", "count")


def render_template(template: str, values: dict[str, str]) -> str:
    """Fill {user} {mention} {server} {count}; unknown {names} are left as written."""
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), template)


def validate_template(template: str) -> None:
    if not template.strip():
        raise ValueError("the welcome text is empty")
    if len(template) > 1500:
        raise ValueError("keep the welcome text under 1500 characters")
    if has_emoji(template):
        raise ValueError("no emoji in the welcome text")
    unknown = set(_PLACEHOLDER.findall(template)) - set(PLACEHOLDERS)
    if unknown:
        raise ValueError(
            f"unknown placeholder(s): {', '.join(sorted(unknown))}; use {', '.join(PLACEHOLDERS)}"
        )


def welcome_embed(template: str, user: str, mention: str, server: str, count: int) -> dict:
    text = render_template(
        template, {"user": user, "mention": mention, "server": server, "count": str(count)}
    )
    return {
        "type": "rich",
        "title": f"Welcome, {user}",
        "description": text,
        "color": COLOURS["info"],
    }


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def _ts(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M UTC")


def case_embed(
    case_no: int,
    action: str,
    target: str,
    target_id: int,
    moderator: str,
    reason: str | None,
    when: datetime,
) -> dict:
    colour = {"warn": "warn", "timeout": "warn", "automod": "warn"}.get(action, "bad")
    return {
        "type": "rich",
        "title": f"Case {case_no}: {action}",
        "color": COLOURS[colour],
        "fields": [
            {"name": "Member", "value": f"{target} ({target_id})", "inline": True},
            {"name": "By", "value": moderator, "inline": True},
            {"name": "Reason", "value": (reason or "No reason given")[:1000], "inline": False},
        ],
        "footer": {"text": _ts(when)},
    }


def log_embed(title: str, colour: str, lines: dict[str, str], when: datetime) -> dict:
    """A generic mod-log entry: message deleted or edited, member joined or left, and so on."""
    fields = [
        {"name": k, "value": (v or "(empty)")[:1000], "inline": len(v or "") < 40}
        for k, v in lines.items()
    ]
    return {
        "type": "rich",
        "title": title[:256],
        "color": COLOURS.get(colour, COLOURS["muted"]),
        "fields": fields[:25],
        "footer": {"text": _ts(when)},
    }


def ticket_name(number: int, username: str) -> str:
    """Thread name like 'ticket-0042-alex', lowercase letters, digits and dashes only."""
    slug = re.sub(r"[^a-z0-9]+", "-", username.lower()).strip("-")[:20] or "member"
    return f"ticket-{number:04d}-{slug}"


def transcript(lines: list[tuple[datetime, str, str]]) -> str:
    """Plain-text transcript: one line per message, oldest first."""
    out = [f"[{_ts(when)}] {author}: {text}" for when, author, text in lines]
    return "\n".join(out) + ("\n" if out else "")
