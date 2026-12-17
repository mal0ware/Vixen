"""A server's layout as plain data, and what changed between two of them.

Pure functions: `take` reads a discord.Guild (or anything shaped like one) into
a dict that can be stored as JSON; `diff` compares two such dicts; `week_report`
turns a diff plus journal counts into the text the owner reads.

Things are matched by Discord ID, so a rename shows as a rename, not as one
thing removed and another added.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any

Snapshot = dict[str, Any]


def _perms(p) -> list[str]:
    return sorted(n for n, v in p if v)


def _overwrites(ch) -> dict[str, dict[str, list[str]]]:
    out: dict[str, dict[str, list[str]]] = {}
    for target, ow in getattr(ch, "overwrites", {}).items():
        allow, deny = ow.pair()
        kind = "role" if hasattr(target, "permissions") else "member"
        out[f"{kind}:{target.id}"] = {"allow": _perms(allow), "deny": _perms(deny)}
    return out


def take(g) -> Snapshot:
    """The server's roles, channels and permission overwrites."""
    roles = {
        str(r.id): {
            "name": r.name,
            "position": r.position,
            "color": str(r.color),
            "hoist": bool(r.hoist),
            "mentionable": bool(r.mentionable),
            "managed": bool(r.managed),
            "perms": _perms(r.permissions),
        }
        for r in g.roles
    }
    channels = {}
    for c in g.channels:
        cat = getattr(c, "category", None)
        channels[str(c.id)] = {
            "name": c.name,
            "type": getattr(getattr(c, "type", None), "name", "unknown"),
            "category": str(cat.id) if cat else None,
            "position": getattr(c, "position", 0),
            "topic": getattr(c, "topic", None),
            "nsfw": bool(getattr(c, "nsfw", False)),
            "overwrites": _overwrites(c),
        }
    return {
        "guild_id": g.id,
        "name": g.name,
        "member_count": getattr(g, "member_count", None),
        "roles": roles,
        "channels": channels,
    }


def _label(snap: Snapshot, key: str) -> str:
    """'role:123' -> '@Name', 'member:5' -> 'member 5', in that snapshot's words."""
    kind, _, sid = key.partition(":")
    if kind == "role" and sid in snap["roles"]:
        return "@" + str(snap["roles"][sid]["name"])
    return f"{kind} {sid}"


def _list_change(old: list[str], new: list[str]) -> str:
    plus = sorted(set(new) - set(old))
    minus = sorted(set(old) - set(new))
    parts = []
    if plus:
        parts.append("+" + ", +".join(plus))
    if minus:
        parts.append("-" + ", -".join(minus))
    return "; ".join(parts)


def diff(old: Snapshot, new: Snapshot) -> list[str]:
    """Human-readable changes from `old` to `new`, roles first, then channels."""
    out: list[str] = []
    if old.get("name") != new.get("name"):
        out.append(f"Server renamed: {old.get('name')} -> {new.get('name')}")

    o_roles, n_roles = old["roles"], new["roles"]
    for rid in n_roles.keys() - o_roles.keys():
        out.append(f"Role added: @{n_roles[rid]['name']}")
    for rid in o_roles.keys() - n_roles.keys():
        out.append(f"Role removed: @{o_roles[rid]['name']}")
    for rid in sorted(o_roles.keys() & n_roles.keys(), key=lambda r: n_roles[r]["position"]):
        a, b = o_roles[rid], n_roles[rid]
        name = b["name"]
        if a["name"] != b["name"]:
            out.append(f"Role renamed: @{a['name']} -> @{b['name']}")
        if a["perms"] != b["perms"]:
            out.append(f"Role @{name} permissions: {_list_change(a['perms'], b['perms'])}")
        for k in ("color", "hoist", "mentionable"):
            if a[k] != b[k]:
                out.append(f"Role @{name} {k}: {a[k]} -> {b[k]}")

    o_ch, n_ch = old["channels"], new["channels"]

    def cat_name(snap: Snapshot, cid: str | None) -> str:
        if cid is None:
            return "no category"
        return str(snap["channels"].get(cid, {}).get("name", cid))

    for cid in n_ch.keys() - o_ch.keys():
        c = n_ch[cid]
        out.append(f"Channel added: #{c['name']} ({c['type']}) in {cat_name(new, c['category'])}")
    for cid in o_ch.keys() - n_ch.keys():
        out.append(f"Channel removed: #{o_ch[cid]['name']}")
    for cid in sorted(o_ch.keys() & n_ch.keys(), key=lambda c: n_ch[c]["position"]):
        a, b = o_ch[cid], n_ch[cid]
        name = b["name"]
        if a["name"] != b["name"]:
            out.append(f"Channel renamed: #{a['name']} -> #{b['name']}")
        if a["category"] != b["category"]:
            out.append(
                f"Channel #{name} moved: {cat_name(old, a['category'])} -> "
                f"{cat_name(new, b['category'])}"
            )
        if (a["topic"] or "") != (b["topic"] or ""):
            out.append(f"Channel #{name} topic changed")
        for key in sorted(a["overwrites"].keys() | b["overwrites"].keys()):
            x = a["overwrites"].get(key)
            y = b["overwrites"].get(key)
            who = _label(new if y else old, key)
            if x is None:
                out.append(f"Channel #{name}: overwrite added for {who}")
            elif y is None:
                out.append(f"Channel #{name}: overwrite removed for {who}")
            elif x != y:
                parts = []
                if x["allow"] != y["allow"]:
                    parts.append("allow " + _list_change(x["allow"], y["allow"]))
                if x["deny"] != y["deny"]:
                    parts.append("deny " + _list_change(x["deny"], y["deny"]))
                out.append(f"Channel #{name}: {who} {'; '.join(parts)}")
    return out


def week_report(
    old: Snapshot | None,
    new: Snapshot,
    events: Iterable[tuple[str, str]],
    messages_by_channel: dict[int, int],
    days: int = 7,
) -> str:
    """The owner's "what changed this week": layout changes, events and activity.

    `events` are (kind, summary) pairs from the journal; `messages_by_channel`
    counts messages per channel ID over the same window.
    """
    lines = [f"What changed in {new['name']} over the last {days} days"]
    lines.append("")
    if old is None:
        lines.append("Layout: no earlier snapshot to compare with yet.")
    else:
        changes = diff(old, new)
        lines.append(f"Layout: {len(changes)} change(s)." if changes else "Layout: no changes.")
        lines += ["  " + c for c in changes[:40]]
        if len(changes) > 40:
            lines.append(f"  ...and {len(changes) - 40} more")

    ev = list(events)
    kinds = Counter(k for k, _ in ev)
    joins, leaves = kinds.get("member_join", 0), kinds.get("member_leave", 0)
    lines.append("")
    lines.append(f"Members: {joins} joined, {leaves} left.")
    other = [(k, s) for k, s in ev if k not in ("member_join", "member_leave")]
    if other:
        lines.append(f"Events: {len(other)}.")
        lines += [f"  {k}: {s}" for k, s in other[-15:]]

    total = sum(messages_by_channel.values())
    lines.append("")
    lines.append(f"Messages: {total}.")
    names = {int(cid): c["name"] for cid, c in new["channels"].items()}
    top = sorted(messages_by_channel.items(), key=lambda kv: -kv[1])[:5]
    for cid, n in top:
        lines.append(f"  #{names.get(cid, cid)}: {n}")
    quiet = [
        c["name"]
        for cid, c in new["channels"].items()
        if c["type"] == "text" and messages_by_channel.get(int(cid), 0) == 0
    ]
    if quiet and total:
        lines.append(f"Quiet text channels: {', '.join('#' + q for q in sorted(quiet)[:10])}")
    return "\n".join(lines)
