"""Pre-designed embeds, stored as JSON files and checked before they are sent.

An embed design is a JSON file in `data/embeds/` (or any folder) shaped like
Discord's own embed object, plus a few conveniences:

    {
      "title": "Rules",
      "description": "...",
      "color": "#58A6FF",            # hex string or int
      "fields": [{"name": "1. Be respectful", "value": "...", "inline": false}],
      "footer": "MΛL's server",       # string or {"text": ...}
      "thumbnail": "https://...",     # string or {"url": ...}
      "image": "https://..."
    }

`load_design` reads and validates one; `to_embed` turns it into a
`discord.Embed`; `to_payload` gives the raw API dict for REST-only posting.
Validation enforces Discord's limits and the server rule of no emoji.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import discord

# Discord embed limits (https://discord.com/developers/docs/resources/message#embed-object-embed-limits)
LIMITS = {
    "title": 256,
    "description": 4096,
    "fields": 25,
    "field_name": 256,
    "field_value": 1024,
    "footer": 2048,
    "author": 256,
    "total": 6000,
}

# Pictographic emoji and the joiners/variation selectors that build them.
# Plain symbols such as the Greek letters in "MΛL" are allowed.
EMOJI_RE = re.compile("[\U0001f000-\U0001faff\U0001fc00-\U0001ffff☀-➿⬀-⯿️‍⃣]")
CUSTOM_EMOJI_RE = re.compile(r"<a?:\w+:\d+>")
SHORTCODE_RE = re.compile(r"(?<![\w:]):[a-z0-9_+-]{2,}:(?![\w:])")


class EmbedDesignError(ValueError):
    """A design breaks Discord's limits or the server's rules."""


def has_emoji(text: str) -> bool:
    return bool(EMOJI_RE.search(text) or CUSTOM_EMOJI_RE.search(text) or SHORTCODE_RE.search(text))


def parse_color(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFFFF:
            raise EmbedDesignError(f"color out of range: {value}")
        return value
    if isinstance(value, str) and re.fullmatch(r"#?[0-9a-fA-F]{6}", value.strip()):
        return int(value.strip().lstrip("#"), 16)
    raise EmbedDesignError(f"color must be '#RRGGBB' or an int, got {value!r}")


def _text(value: Any, key: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get(key)
    return None if value is None else str(value)


@dataclass(frozen=True)
class EmbedDesign:
    title: str | None
    description: str | None
    color: int
    fields: tuple[tuple[str, str, bool], ...]
    footer: str | None
    author: str | None
    url: str | None
    thumbnail: str | None
    image: str | None

    @property
    def total_chars(self) -> int:
        parts = [self.title, self.description, self.footer, self.author]
        n = sum(len(p) for p in parts if p)
        return n + sum(len(a) + len(b) for a, b, _ in self.fields)


def parse_design(data: dict[str, Any]) -> EmbedDesign:
    """Validate a design dict and return it in normal form."""
    if not isinstance(data, dict):
        raise EmbedDesignError("a design must be a JSON object")
    fields_raw = data.get("fields") or []
    if not isinstance(fields_raw, list) or not all(isinstance(f, dict) for f in fields_raw):
        raise EmbedDesignError("fields must be a list of objects")
    if len(fields_raw) > LIMITS["fields"]:
        raise EmbedDesignError(f"too many fields: {len(fields_raw)} > {LIMITS['fields']}")
    fields = []
    for i, f in enumerate(fields_raw, 1):
        name, value = str(f.get("name", "")).strip(), str(f.get("value", "")).strip()
        if not name or not value:
            raise EmbedDesignError(f"field {i} needs both a name and a value")
        if len(name) > LIMITS["field_name"] or len(value) > LIMITS["field_value"]:
            raise EmbedDesignError(f"field {i} is too long")
        fields.append((name, value, bool(f.get("inline", False))))

    d = EmbedDesign(
        title=_text(data.get("title"), "text"),
        description=_text(data.get("description"), "text"),
        color=parse_color(data.get("color")),
        fields=tuple(fields),
        footer=_text(data.get("footer"), "text"),
        author=_text(data.get("author"), "name"),
        url=_text(data.get("url"), "url"),
        thumbnail=_text(data.get("thumbnail"), "url"),
        image=_text(data.get("image"), "url"),
    )
    for key, limit_key in (
        ("title", "title"),
        ("description", "description"),
        ("footer", "footer"),
        ("author", "author"),
    ):
        v = getattr(d, key)
        if v and len(v) > LIMITS[limit_key]:
            raise EmbedDesignError(f"{key} is longer than {LIMITS[limit_key]} characters")
    if not (d.title or d.description or d.fields):
        raise EmbedDesignError("a design needs a title, a description or fields")
    if d.total_chars > LIMITS["total"]:
        raise EmbedDesignError(f"embed text totals {d.total_chars} > {LIMITS['total']} characters")
    texts = [d.title, d.description, d.footer, d.author] + [t for f in d.fields for t in f[:2]]
    if any(t and has_emoji(t) for t in texts):
        raise EmbedDesignError("emoji are not allowed in embeds")
    for key in ("url", "thumbnail", "image"):
        v = getattr(d, key)
        if v and not v.startswith("https://"):
            raise EmbedDesignError(f"{key} must be an https:// URL")
    return d


def load_design(path: str | Path) -> EmbedDesign:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise EmbedDesignError(f"can't read {Path(path).name}: {e}") from e
    return parse_design(data)


def design_names(folder: str | Path) -> list[str]:
    return sorted(p.stem for p in Path(folder).glob("*.json"))


def to_payload(d: EmbedDesign) -> dict[str, Any]:
    """Raw Discord API embed object, for REST-only posting."""
    out: dict[str, Any] = {"type": "rich", "color": d.color}
    if d.title:
        out["title"] = d.title
    if d.description:
        out["description"] = d.description
    if d.url:
        out["url"] = d.url
    if d.fields:
        out["fields"] = [{"name": n, "value": v, "inline": i} for n, v, i in d.fields]
    if d.footer:
        out["footer"] = {"text": d.footer}
    if d.author:
        out["author"] = {"name": d.author}
    if d.thumbnail:
        out["thumbnail"] = {"url": d.thumbnail}
    if d.image:
        out["image"] = {"url": d.image}
    return out


def to_embed(d: EmbedDesign) -> discord.Embed:
    return discord.Embed.from_dict(to_payload(d))
