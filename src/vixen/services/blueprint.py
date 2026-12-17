"""Server blueprints (Architect phase 3): a server layout as YAML.

A blueprint names roles, categories and channels. `compile_plan` compares it
with a live server snapshot (services/server_snapshot.take) and returns the
plan steps that would create what's missing, plus notes on what already
exists or differs. Nothing is changed here: the steps go through the Claude
bridge's normal show, Approve and apply path, so every rule of the bridge
applies (grantable permissions only, no emoji, and so on). A blueprint never
deletes or edits anything that's already there.

Format (every key but `name` is optional):

    name: Study group
    roles:
      - name: Member
        color: "#5865F2"
        hoist: true
        mentionable: false
        permissions: [send_messages, attach_files]
    categories:
      - name: Info
        private_to: [Staff]          # only these roles (and Vixen) can see it
        private: true                # hidden from @everyone (implied by private_to)
        hidden_from: [Newbies]       # these roles can't see it
        deny_everyone: [connect]     # taken from @everyone (any permission name)
        channels:
          - {name: rules, topic: "Read me first", read_only: true}
          - {name: lounge, type: voice}
    channels:                        # outside any category
      - {name: general}

`export(snapshot)` turns a live server back into a blueprint, so "set up this
server like that one" is: export the first, check it, apply it to the second.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any

import discord
import yaml

from vixen.services.embeds import has_emoji

MAX_BYTES = 256_000
MAX_ROLES = 250  # Discord's own limit
MAX_CATEGORIES = 50
MAX_CHANNELS = 500  # Discord's own limit
MAX_NAME = 100
MAX_TOPIC = 1024

ROLE_KEYS = {"name", "color", "hoist", "mentionable", "permissions"}
CATEGORY_KEYS = {
    "name",
    "private",
    "private_to",
    "hidden_from",
    "deny_everyone",
    "deny_roles",
    "channels",
}
CHANNEL_KEYS = {
    "name",
    "type",
    "topic",
    "read_only",
    "private",
    "private_to",
    "hidden_from",
    "deny_everyone",
    "deny_roles",
    "nsfw",
}
TOP_KEYS = {"name", "roles", "categories", "channels", "everyone_lacks"}

# Every permission name as the snapshot spells it, View aside (gating handles View). A
# source whose @everyone lacks some of them ("verify to chat", no @everyone pings) exports
# them as everyone_lacks, so the copy isn't more open than the source.
EVERYDAY = tuple(n for n, _ in discord.Permissions() if n != "read_messages")
# Permissions that only exist server-wide: a channel overwrite can't take them away.
OUT_OF_REACH = (
    "is out of reach here (above Vixen, a bot's or integration's, or named like @everyone)"
)

SERVER_ONLY = frozenset(
    {
        "administrator",
        "kick_members",
        "ban_members",
        "manage_guild",
        "view_audit_log",
        "view_guild_insights",
        "change_nickname",
        "manage_nicknames",
        "moderate_members",
        "view_creator_monetization_analytics",
        "manage_expressions",
        "create_expressions",
        "create_events",
        "manage_events",
    }
)


class BlueprintError(ValueError):
    """The blueprint is malformed or breaks a limit. The message says where."""


@dataclass
class Channel:
    name: str
    type: str = "text"
    topic: str | None = None
    read_only: bool = False
    private_to: list[str] = field(default_factory=list)
    private: bool = False
    hidden_from: list[str] = field(default_factory=list)
    deny_everyone: list[str] = field(default_factory=list)
    deny_roles: dict[str, list[str]] = field(default_factory=dict)
    nsfw: bool = False


@dataclass
class Category:
    name: str
    private_to: list[str] = field(default_factory=list)
    private: bool = False
    hidden_from: list[str] = field(default_factory=list)
    deny_everyone: list[str] = field(default_factory=list)
    deny_roles: dict[str, list[str]] = field(default_factory=dict)
    channels: list[Channel] = field(default_factory=list)


@dataclass
class Role:
    name: str
    color: str | None = None
    hoist: bool = False
    mentionable: bool = False
    permissions: list[str] = field(default_factory=list)


@dataclass
class Blueprint:
    name: str
    everyone_lacks: list[str] = field(default_factory=list)
    roles: list[Role] = field(default_factory=list)
    categories: list[Category] = field(default_factory=list)
    channels: list[Channel] = field(default_factory=list)


# ---------------------------------------------------------------------- parsing


def _keys(d: Any, allowed: set[str], where: str) -> dict:
    if not isinstance(d, dict):
        raise BlueprintError(f"{where}: expected a mapping")
    extra = sorted(str(k) for k in d if k not in allowed)
    if extra:
        raise BlueprintError(f"{where}: unknown key(s) {', '.join(extra)}")
    return d


def canonical(name: str, where: str) -> str:
    """A permission name as the snapshot spells it (view_channel is read_messages,
    use_external_emojis is external_emojis); unknown names are refused."""
    if name not in discord.Permissions.VALID_FLAGS:
        raise BlueprintError(f"{where}: unknown permission {name!r}")
    bit = discord.Permissions(**{name: True}).value
    for n, on in discord.Permissions(bit):
        if on:
            return n
    return name


def _str(v: Any, where: str, limit: int = MAX_NAME, required: bool = True) -> str | None:
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v.strip():
        raise BlueprintError(f"{where}: must be non-empty text")
    if len(v) > limit:
        raise BlueprintError(f"{where}: longer than {limit} characters")
    return v.strip()


def _name(v: Any, where: str) -> str:
    """A required name: _str with required=True never returns None."""
    s = _str(v, where)
    assert s is not None
    return s


def _bool(v: Any, where: str) -> bool:
    if not isinstance(v, bool):
        raise BlueprintError(f"{where}: must be true or false")
    return v


def _names(v: Any, where: str) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise BlueprintError(f"{where}: must be a list of names")
    return [x.strip() for x in v]


def _role_denies(v: Any, where: str) -> dict[str, list[str]]:
    """deny_roles: {RoleName: [permission, ...]}, names in one spelling."""
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise BlueprintError(f"{where}: must map role names to lists of permissions")
    out = {}
    for role, perms in v.items():
        if not isinstance(role, str) or not role.strip():
            raise BlueprintError(f"{where}: role names must be text")
        out[role.strip()] = [canonical(n, f"{where}.{role}") for n in _names(perms, where)]
    return out


def _channel(d: Any, where: str) -> Channel:
    d = _keys(d, CHANNEL_KEYS, where)
    kind = d.get("type", "text")
    if kind not in ("text", "voice"):
        raise BlueprintError(f"{where}: type must be text or voice")
    ch = Channel(
        name=_name(d.get("name"), f"{where}.name"),
        type=kind,
        topic=_str(d.get("topic"), f"{where}.topic", MAX_TOPIC, required=False),
        read_only=_bool(d.get("read_only", False), f"{where}.read_only"),
        private_to=_names(d.get("private_to"), f"{where}.private_to"),
        private=_bool(d.get("private", False), f"{where}.private"),
        hidden_from=_names(d.get("hidden_from"), f"{where}.hidden_from"),
        deny_everyone=[
            canonical(n, f"{where}.deny_everyone")
            for n in _names(d.get("deny_everyone"), f"{where}.deny_everyone")
        ],
        nsfw=_bool(d.get("nsfw", False), f"{where}.nsfw"),
        deny_roles=_role_denies(d.get("deny_roles"), f"{where}.deny_roles"),
    )
    if set(ch.deny_everyone) & {"view_channel", "read_messages"}:
        ch.private = True  # hiding from @everyone is what private means
        ch.deny_everyone = [
            n for n in ch.deny_everyone if n not in ("view_channel", "read_messages")
        ]
    ch.private = ch.private or bool(ch.private_to)
    if kind == "voice" and (ch.topic or ch.read_only):
        raise BlueprintError(f"{where}: voice channels have no topic or read_only")
    return ch


def parse(text: str) -> Blueprint:
    """A Blueprint from YAML text, or BlueprintError saying what's wrong."""
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise BlueprintError(f"blueprint is larger than {MAX_BYTES} bytes")
    try:
        data = yaml.safe_load(text)  # plain data only: no tags, no code
    except yaml.YAMLError as e:
        raise BlueprintError(f"not valid YAML: {e}") from None
    d = _keys(data, TOP_KEYS, "blueprint")
    bp = Blueprint(name=_name(d.get("name"), "name"))
    bp.everyone_lacks = [
        canonical(n, "everyone_lacks") for n in _names(d.get("everyone_lacks"), "everyone_lacks")
    ]
    for i, r in enumerate(d.get("roles") or []):
        w = f"roles[{i}]"
        r = _keys(r, ROLE_KEYS, w)
        bp.roles.append(
            Role(
                name=_name(r.get("name"), f"{w}.name"),
                color=_str(r.get("color"), f"{w}.color", 7, required=False),
                hoist=_bool(r.get("hoist", False), f"{w}.hoist"),
                mentionable=_bool(r.get("mentionable", False), f"{w}.mentionable"),
                permissions=[
                    canonical(n, f"{w}.permissions")
                    for n in _names(r.get("permissions"), f"{w}.permissions")
                ],
            )
        )
    for i, c in enumerate(d.get("categories") or []):
        w = f"categories[{i}]"
        c = _keys(c, CATEGORY_KEYS, w)
        bp.categories.append(
            Category(
                name=_name(c.get("name"), f"{w}.name"),
                private_to=_names(c.get("private_to"), f"{w}.private_to"),
                private=_bool(c.get("private", False), f"{w}.private") or bool(c.get("private_to")),
                hidden_from=_names(c.get("hidden_from"), f"{w}.hidden_from"),
                deny_everyone=[
                    canonical(n, f"{w}.deny_everyone")
                    for n in _names(c.get("deny_everyone"), f"{w}.deny_everyone")
                ],
                deny_roles=_role_denies(c.get("deny_roles"), f"{w}.deny_roles"),
                channels=[
                    _channel(x, f"{w}.channels[{j}]") for j, x in enumerate(c.get("channels") or [])
                ],
            )
        )
    bp.channels = [_channel(x, f"channels[{j}]") for j, x in enumerate(d.get("channels") or [])]
    for c in bp.categories:
        if set(c.deny_everyone) & {"view_channel", "read_messages"}:
            c.private = True
            c.deny_everyone = [
                n for n in c.deny_everyone if n not in ("view_channel", "read_messages")
            ]
    check_limits(bp)
    return bp


def odd_name(name: str) -> bool:
    """Emoji, symbols or invisible characters: plans refuse these, so blueprints skip them."""
    if has_emoji(name):
        return True
    return any(unicodedata.category(ch) in ("So", "Cf", "Co", "Cs", "Cc") for ch in name)


def chan_key(name: str, kind: str = "text") -> str:
    """How Discord names a channel: a text channel "Rules Room" becomes "rules-room"; a
    voice channel keeps its name as typed (compared without case)."""
    if kind == "voice":
        return name.strip().lower()
    return "-".join(name.strip().lower().split())


def check_limits(bp: Blueprint) -> None:
    n_ch = len(bp.channels) + sum(len(c.channels) for c in bp.categories)
    if len(bp.roles) > MAX_ROLES:
        raise BlueprintError(f"more than {MAX_ROLES} roles")
    if len(bp.categories) > MAX_CATEGORIES:
        raise BlueprintError(f"more than {MAX_CATEGORIES} categories")
    if n_ch > MAX_CHANNELS:
        raise BlueprintError(f"more than {MAX_CHANNELS} channels")
    seen: set[str] = set()
    for r in bp.roles:
        k = r.name.lower()
        if k in seen:
            raise BlueprintError(f"role {r.name!r} is listed twice")
        seen.add(k)
    seen = set()
    for c in bp.categories:
        if c.name.lower() in seen:
            raise BlueprintError(f"category {c.name!r} is listed twice")
        seen.add(c.name.lower())
    names = [(None, ch.type, chan_key(ch.name, ch.type)) for ch in bp.channels] + [
        (c.name.lower(), ch.type, chan_key(ch.name, ch.type))
        for c in bp.categories
        for ch in c.channels
    ]
    dup = sorted({n[2] for n in names if names.count(n) > 1})
    if dup:
        raise BlueprintError(f"channel name(s) listed twice: {', '.join(dup)}")


# ---------------------------------------------------------------------- compiling


@dataclass
class Compiled:
    actions: list[dict]
    notes: list[str]


def _lower_index(items: dict, key: str = "name") -> dict[str, dict]:
    return {v[key].lower(): v for v in items.values()}


def merge_overwrite_steps(actions: list[dict]) -> list[dict]:
    """One permission step per (created thing, target): Discord's cache may not show an
    earlier step yet, so a second step on the same pair could undo the first. Denies win
    over allows for the same permission. Step numbers are renumbered to match."""
    kept: list[dict] = []
    seen: dict[tuple, dict] = {}
    new_index: dict[int, int] = {}
    for i, a in enumerate(actions, 1):
        if a["op"] == "set_channel_permissions" and a.get("ref_step"):
            key = (a["ref_step"], str(a["target"]).lower())
            if key in seen:
                m = seen[key]
                deny = list(dict.fromkeys([*m.get("deny", []), *a.get("deny", [])]))
                allow = [
                    p
                    for p in dict.fromkeys([*m.get("allow", []), *a.get("allow", [])])
                    if p not in deny
                ]
                m.pop("allow", None)
                m.pop("deny", None)
                if allow:
                    m["allow"] = allow
                if deny:
                    m["deny"] = deny
                continue
            a = dict(a)
            seen[key] = a
        kept.append(a)
        new_index[i] = len(kept)
    for a in kept:
        if a.get("ref_step"):
            a["ref_step"] = new_index[a["ref_step"]]
    return kept


def _hidden(snap: dict, c: dict) -> bool:
    """Whether @everyone can't see this channel (its own overwrite, or server-wide)."""
    everyone = next((rid for rid, r in snap["roles"].items() if r["name"] == "@everyone"), None)
    ow = c.get("overwrites", {}).get(f"role:{everyone}", {})
    if "read_messages" in ow.get("deny", []):
        return True
    server_view = "read_messages" in snap["roles"].get(everyone, {}).get("perms", ["read_messages"])
    return not server_view and "read_messages" not in ow.get("allow", [])


def compile_plan(
    bp: Blueprint,
    snap: dict,
    grantable=None,
    gated: bool = False,
    unreachable: frozenset[str] | set[str] = frozenset(),
) -> Compiled:
    """Plan steps that create what the blueprint has and the server lacks.

    Existing things are left alone; differences are listed in notes so the
    owner sees them, but a blueprint never edits or deletes. `grantable(name)`
    says which permissions a plan may grant; the rest are dropped with a note.
    On a `gated` server (@everyone can't see channels server-wide) View Channel
    is dropped from roles too. Names with emoji or symbols are skipped with a note.
    """
    actions: list[dict] = []
    notes: list[str] = []
    # A role named "Everyone" would be read as @everyone: treat it like a role Vixen can't
    # touch (no give-backs, not a viewer, and nothing is made that would need to hide from it).
    unreachable = {n.lower() for n in unreachable} | {"everyone", "@everyone"}
    roles = _lower_index(snap["roles"])
    cat_names = {
        cid: c["name"].lower() for cid, c in snap["channels"].items() if c["type"] == "category"
    }
    chans = {
        # (category, kind, name): voice and stage are "voice", text, announcement and the
        # rest are "text"; a channel only matches one in the same category.
        (
            cat_names.get(c["category"]) if c.get("category") else None,
            "voice" if c["type"] in ("voice", "stage_voice") else "text",
            chan_key(c["name"], "voice" if c["type"] in ("voice", "stage_voice") else "text"),
        ): c
        for c in snap["channels"].values()
        if c["type"] != "category"
    }
    cats = {c["name"].lower(): c for c in snap["channels"].values() if c["type"] == "category"}
    planned_roles = set(roles)

    def hide_steps(name: str, hidden: list[str], ref: int) -> None:
        """Deny View to each role on the thing created by step `ref` (by number, so a
        category and a channel with the same name can't be mixed up)."""
        for role in check_roles(hidden, f"{name} hidden_from"):
            actions.append(
                {
                    "op": "set_channel_permissions",
                    "channel": name,
                    "ref_step": ref,
                    "target": role,
                    "deny": ["view_channel"],
                }
            )

    for r in bp.roles:
        if odd_name(r.name):
            notes.append(f"role {r.name!r} skipped: emoji or symbols in the name")
            continue
        if r.name.strip().lstrip("@").lower() == "everyone":
            notes.append(f"role {r.name!r} skipped: it would be confused with @everyone")
            continue
        have = roles.get(r.name.lower())
        if have is None:
            a: dict = {"op": "create_role", "name": r.name}
            if r.color:
                a["color"] = r.color
            if r.hoist:
                a["hoist"] = True
            if r.mentionable:
                a["mentionable"] = True
            perms = list(r.permissions)
            if gated and {"view_channel", "read_messages"} & set(perms):
                perms = [n for n in perms if n not in ("view_channel", "read_messages")]
                notes.append(
                    f"@{r.name}: View Channel left out (this server hides channels "
                    "from @everyone); grant by hand if wanted"
                )
            if grantable is not None:
                dropped = [n for n in perms if not grantable(n)]
                perms = [n for n in perms if grantable(n)]
                if dropped:
                    notes.append(
                        f"@{r.name}: {', '.join(dropped)} left out; grant by hand if wanted"
                    )
            if perms:
                a["permissions"] = perms
            actions.append(a)
            planned_roles.add(r.name.lower())
        else:
            for k in ("color", "hoist", "mentionable"):
                want = getattr(r, k)
                if k == "color" and want and want.lower() != str(have["color"]).lower():
                    notes.append(f"@{r.name} exists with color {have['color']}; left as it is")
                elif k != "color" and want != have[k]:
                    notes.append(f"@{r.name} exists with {k}={have[k]}; left as it is")
            alias = {"view_channel": "read_messages"}
            missing = sorted({alias.get(n, n) for n in r.permissions} - set(have["perms"]))
            if missing:
                notes.append(f"@{r.name} exists without {', '.join(missing)}; left as it is")
            extra = sorted(set(have["perms"]) - {alias.get(n, n) for n in r.permissions})
            if extra:
                notes.append(
                    f"@{r.name} exists with more than the blueprint gives "
                    f"({', '.join(extra)}); left as it is, change it by hand if that's wrong"
                )

    def check_roles(names: list[str], where: str) -> list[str]:
        if any(n.strip().lower() in ("@everyone", "everyone") for n in names):
            raise BlueprintError(f"{where}: @everyone isn't a role you can list here")
        odd = [n for n in names if odd_name(n)]
        if odd:
            notes.append(
                f"{where}: role(s) {', '.join(odd)} left out (emoji or symbols in the name); "
                "add them by hand"
            )
            names = [n for n in names if not odd_name(n)]
        unknown = [n for n in names if n.lower() not in planned_roles]
        if unknown:
            why = (
                " (names with emoji or symbols are skipped)" if any(map(odd_name, unknown)) else ""
            )
            raise BlueprintError(f"{where}: unknown role(s) {', '.join(unknown)}{why}")
        return names

    role_ids = {r["name"].lower(): rid for rid, r in snap["roles"].items()}
    everyone = role_ids.get("@everyone")
    target_everyone = set(snap["roles"].get(everyone, {}).get("perms", [])) if everyone else set()
    server_only = [p for p in bp.everyone_lacks if p in SERVER_ONLY and p in target_everyone]
    lacks_view = "read_messages" in bp.everyone_lacks and "read_messages" in target_everyone
    if lacks_view:
        notes.append(
            "the blueprint's @everyone can't see channels server-wide: every new channel and "
            "category is made private"
        )
    lacks_now = [
        p
        for p in bp.everyone_lacks
        if p in target_everyone and p not in SERVER_ONLY and p != "read_messages"
    ]
    if server_only:
        notes.insert(
            0,
            f"@everyone here has {', '.join(server_only)}, the blueprint's doesn't; those are "
            "server-wide only, so change @everyone's server permissions by hand",
        )
    holders: dict[str, list[str]] = {}
    for r in bp.roles:
        role_perms = {"read_messages" if n == "view_channel" else n for n in r.permissions}
        mine = [p for p in lacks_now if p in role_perms]
        if grantable is not None:
            kept = [p for p in mine if grantable(p)]
            if len(kept) < len(mine):
                notes.append(
                    f"@{r.name} can't be given back {', '.join(p for p in mine if p not in kept)} "
                    "in new channels (a plan can't grant it): the copy is stricter for them"
                )
            mine = kept
        if mine and r.name.lower() in unreachable:
            notes.append(
                f"@{r.name} {OUT_OF_REACH}, so it isn't given back "
                f"{', '.join(mine)} in new channels: stricter for them"
            )
            mine = []
        if mine and not odd_name(r.name):
            holders[r.name] = mine
    if lacks_now:
        notes.append(
            f"@everyone here can {', '.join(lacks_now)}, the blueprint's can't: every new "
            "channel and category denies that to @everyone"
            + (f" and allows it to {', '.join('@' + n for n in holders)}" if holders else "")
            + "; existing channels and @everyone's server permissions are left as they are"
        )

    def role_deny_steps(name: str, ref: int, denies: dict[str, list[str]]) -> None:
        for wanted, perms in denies.items():
            (role,) = check_roles([wanted], f"{name} deny_roles") or (None,)
            if role is None or not perms:
                continue
            actions.append(
                {
                    "op": "set_channel_permissions",
                    "channel": name,
                    "ref_step": ref,
                    "target": role,
                    "deny": list(perms),
                }
            )

    held: dict[tuple[str, tuple[str, ...]], list[str]] = {}

    def everyday_steps(
        name: str,
        ref: int,
        kept_denied: set[str] | frozenset = frozenset(),
        role_denied: dict[str, list[str]] | None = None,
    ) -> None:
        """The blueprint's @everyone lacks some everyday permissions: deny them here, and
        give them back to the roles that hold them."""
        if not lacks_now:
            return
        actions.append(
            {
                "op": "set_channel_permissions",
                "channel": name,
                "ref_step": ref,
                "target": "@everyone",
                "deny": list(lacks_now),
            }
        )
        for role, perms in holders.items():
            # A role allow beats an @everyone deny on the same channel, so never give back
            # what this channel denies to everyone (read_only, deny_everyone).
            # A role allow beats every role deny on the channel, so a permission any role is
            # denied here (a Muted role) is given back to nobody: a member with both roles
            # would otherwise get it.
            denied_any = {x for v in (role_denied or {}).values() for x in v}
            give = [p for p in perms if p not in kept_denied and p not in denied_any]
            held_back = [p for p in perms if p in denied_any and p not in kept_denied]
            if held_back:
                held.setdefault((role, tuple(held_back)), []).append(name)
            if not give:
                continue
            actions.append(
                {
                    "op": "set_channel_permissions",
                    "channel": name,
                    "ref_step": ref,
                    "target": role,
                    "allow": give,
                }
            )

    def existing_role_notes(label: str, have: dict, role_deny: dict, everyone_deny: set) -> None:
        """Role-level differences on something that already exists: a role deny the blueprint
        wants that isn't there, or a role allow that undoes an @everyone deny it wants."""
        ows = have.get("overwrites", {})
        for role, perms in role_deny.items():
            rid = role_ids.get(role.lower())
            got = set(ows.get(f"role:{rid}", {}).get("deny", [])) if rid else set()
            missing = sorted(set(perms) - got)
            if missing:
                notes.append(
                    f"{label} already exists without @{role} deny {', '.join(missing)} that "
                    "the blueprint wants; change it by hand"
                )
        for key, pair in ows.items():
            kind, _, rid = key.partition(":")
            if kind != "role" or rid == everyone:
                continue
            undo = sorted(set(pair.get("allow", [])) & set(everyone_deny))
            if undo:
                name = snap["roles"].get(rid, {}).get("name", rid)
                notes.append(
                    f"{label} already exists and lets @{name} {', '.join(undo)}, which the "
                    "blueprint denies to @everyone; change it by hand if that's wrong"
                )

    def visibility_notes(
        label: str, have: dict, private: bool, to: list[str], hidden_from: list[str]
    ) -> None:
        """What an existing channel or category shows that the blueprint would hide."""
        if private and not _hidden(snap, have):
            notes.append(
                f"{label} already exists and is PUBLIC, but the blueprint wants it "
                "private; left as it is, change it by hand"
            )
            return
        ows = have.get("overwrites", {})

        def sees(rid: str) -> bool:
            pair = ows.get(f"role:{rid}", {})
            if "read_messages" in pair.get("deny", []):
                return False
            if "read_messages" in pair.get("allow", []) or not _hidden(snap, have):
                return True
            # On a gated server a role can see channels through its server-wide permission.
            role = snap["roles"].get(rid, {})
            everyone_deny = "read_messages" in ows.get(f"role:{everyone}", {}).get("deny", [])
            return "read_messages" in role.get("perms", []) and not everyone_deny

        for name in hidden_from:
            rid = role_ids.get(name.lower())
            if rid is not None and sees(rid):
                notes.append(
                    f"{label} already exists and is VISIBLE to @{name}, which the "
                    "blueprint hides; change it by hand"
                )
        if private:
            allowed = {name.lower() for name in to}
            for rid, role in snap["roles"].items():
                if role["name"] == "@everyone" or role["name"].lower() in allowed:
                    continue
                if sees(rid):
                    notes.append(
                        f"{label} already exists and is also visible to "
                        f"@{role['name']}; change it by hand if that's wrong"
                    )

    def channel_steps(
        ch: Channel, category: str | None, cat: Category | None = None, cat_exists: bool = False
    ) -> None:
        if odd_name(ch.name):
            notes.append(f"#{ch.name} skipped: emoji or symbols in the name")
            return
        private, roles_ = ch.private, list(ch.private_to)
        hidden = list(ch.hidden_from)
        if cat is not None and not private and cat.private:
            own_hides = list(ch.hidden_from) + [
                r for r, perms in ch.deny_roles.items() if "read_messages" in perms
            ]
            if own_hides:
                # The category's viewers would get a View allow, and a role allow beats every
                # role deny: a member with both roles would see what this channel hides.
                private, roles_ = True, []
                notes.append(
                    f"#{ch.name} hides itself from {', '.join(own_hides)}, so it doesn't take "
                    f"{cat.name}'s viewers: it is private to nobody but Vixen and admins"
                )
            else:
                private, roles_ = True, list(cat.private_to)  # the category's privacy, explicit
                if not ch.private:
                    notes.append(f"#{ch.name} is private like its category {cat.name}")
        if lacks_view and not private:
            private = True  # the source hides channels from @everyone server-wide
        wanted_deny = list(ch.deny_everyone)
        if cat is not None:
            # Always its own deny steps: a new channel copies the category from Discord's
            # cache, which may not have the category's hide or denies yet.
            hidden = sorted(set(hidden) | set(cat.hidden_from))
            wanted_deny += [n for n in cat.deny_everyone if n not in wanted_deny]
        role_deny = {k: list(v) for k, v in ch.deny_roles.items()}
        if cat is not None:
            for k, v in cat.deny_roles.items():
                role_deny[k] = list(dict.fromkeys([*role_deny.get(k, []), *v]))
        blocked = [n for n in [*hidden, *role_deny] if n.lower() in unreachable]
        if blocked:
            notes.append(
                f"#{ch.name} skipped: it should hide from or deny {', '.join(blocked)}, which "
                f"{OUT_OF_REACH}; create it by hand"
            )
            return
        odd_hidden = [n for n in [*hidden, *role_deny] if odd_name(n)]
        if odd_hidden:
            notes.append(
                f"#{ch.name} skipped: it should be hidden from {', '.join(odd_hidden)}, whose "
                "name has emoji or symbols; create it by hand"
            )
            return
        have = chans.get(
            (category.lower() if category else None, ch.type, chan_key(ch.name, ch.type))
        )
        if have is not None:
            before = len(notes)
            visibility_notes(f"#{ch.name}", have, private, roles_, hidden)
            if ch.nsfw and not have.get("nsfw"):
                notes.append(
                    f"#{ch.name} already exists and is NOT age-restricted, but the blueprint "
                    "wants it NSFW; change it by hand"
                )
            ev = have.get("overwrites", {}).get(f"role:{everyone}", {}).get("deny", [])
            want = set(wanted_deny) | ({"send_messages"} if ch.read_only else set())
            lacking = sorted(n for n in want if n not in ev)
            if lacking:
                notes.append(
                    f"#{ch.name} already exists without @everyone deny {', '.join(lacking)} "
                    "that the blueprint wants; change it by hand"
                )
            existing_role_notes(f"#{ch.name}", have, role_deny, want)
            if len(notes) == before:
                notes.append(f"#{ch.name} already exists; left as it is")
            return
        op = "create_voice_channel" if ch.type == "voice" else "create_text_channel"
        a: dict = {"op": op, "name": ch.name}
        if category:
            a["category"] = category
        if ch.nsfw:
            a["nsfw"] = True
        if ch.topic and odd_name(ch.topic):
            notes.append(f"#{ch.name}: topic left out (emoji or symbols in it)")
        elif ch.topic:
            a["topic"] = ch.topic
        if category:
            # The channel states all of the blueprint's permissions itself and keeps only the
            # category's denies: copying the category's allows (which Discord's cache may or
            # may not show yet) could make it more open than the blueprint.
            a["own_permissions"] = True
        too_high = [r for r in roles_ if r.lower() in unreachable]
        if too_high:
            roles_ = [r for r in roles_ if r.lower() not in unreachable]
            notes.append(
                f"#{ch.name}: {', '.join(too_high)} {OUT_OF_REACH}, so it "
                "isn't given View; add it by hand (Administrator roles see it anyway)"
            )
        view_hides = [*hidden, *(r for r, perms in role_deny.items() if "read_messages" in perms)]
        if private and roles_ and view_hides:
            # A View allow beats every role's View deny: a member with a viewer role and a
            # hidden role would see it. Keep the hide: nobody gets the allow.
            notes.append(
                f"#{ch.name} is meant for {', '.join(roles_)} but hidden from "
                f"{', '.join(view_hides)}; an allow would beat the hide, so it is private to "
                "nobody but Vixen and admins. Open it by hand if that's wrong"
            )
            roles_ = []
        if private:
            a["private"] = True
            if roles_:
                kept = check_roles(roles_, f"#{ch.name}")
                if kept:
                    a["private_to_roles"] = kept
        actions.append(a)
        ref = len(actions)
        if hidden:
            hide_steps(ch.name, hidden, ref)
        role_deny_steps(ch.name, ref, role_deny)
        # Never give back what the target's existing category denies to anyone either: its
        # denies stay on the new channel, and a give-back would beat them.
        cat_have = cats.get(category.lower()) if category else None
        cat_denied = {
            n for pair in (cat_have or {}).get("overwrites", {}).values() for n in pair["deny"]
        }
        everyday_steps(
            ch.name,
            ref,
            set(wanted_deny) | ({"send_messages"} if ch.read_only else set()) | cat_denied,
            role_deny,
        )
        deny = list(wanted_deny)
        if ch.read_only and "send_messages" not in deny:
            deny.append("send_messages")
        if deny:
            actions.append(
                {
                    "op": "set_channel_permissions",
                    "channel": ch.name,
                    "ref_step": ref,
                    "target": "@everyone",
                    "deny": deny,
                }
            )

    for c in bp.categories:
        if odd_name(c.name):
            notes.append(f"category {c.name!r} and its channels skipped: emoji or symbols")
            continue
        blocked = [n for n in [*c.hidden_from, *c.deny_roles] if n.lower() in unreachable]
        if blocked and c.name.lower() not in cats:
            notes.append(
                f"category {c.name} and its channels skipped: it should hide from or deny "
                f"{', '.join(blocked)}, which {OUT_OF_REACH}; "
                "create it by hand"
            )
            continue
        odd_hidden = [n for n in c.hidden_from if odd_name(n)]
        if odd_hidden:
            notes.append(
                f"category {c.name} and its channels skipped: it should be hidden from "
                f"{', '.join(odd_hidden)}, whose name has emoji or symbols; create it by hand"
            )
            continue
        have = cats.get(c.name.lower())
        if have is not None:
            before = len(notes)
            visibility_notes(
                f"category {c.name}", have, c.private, list(c.private_to), list(c.hidden_from)
            )
            ev = have.get("overwrites", {}).get(f"role:{everyone}", {}).get("deny", [])
            existing_role_notes(f"category {c.name}", have, c.deny_roles, set(c.deny_everyone))
            lacking = sorted(n for n in c.deny_everyone if n not in ev)
            if lacking:
                notes.append(
                    f"category {c.name} already exists without @everyone deny "
                    f"{', '.join(lacking)}; its new channels get it, the category doesn't"
                )
            if c.private or c.hidden_from or c.deny_everyone:
                notes.append(
                    f"category {c.name} already exists; its new channels get the blueprint's "
                    "permissions instead of copying the category's (the category isn't changed)"
                )
            elif len(notes) == before:
                notes.append(
                    f"category {c.name} already exists; new channels in it keep only its denies "
                    "and the blueprint's own permissions"
                )
        else:
            a = {"op": "create_category", "name": c.name}
            cat_hides = [
                *c.hidden_from,
                *(r for r, perms in c.deny_roles.items() if "read_messages" in perms),
            ]
            cat_viewers = [r for r in c.private_to if r.lower() not in unreachable]
            if len(cat_viewers) < len(c.private_to):
                notes.append(
                    f"category {c.name}: "
                    f"{', '.join(r for r in c.private_to if r.lower() in unreachable)} "
                    f"{OUT_OF_REACH}, so it isn't given View; add it by "
                    "hand (Administrator roles see it anyway)"
                )
            if (c.private or lacks_view) and cat_viewers and cat_hides:
                notes.append(
                    f"category {c.name} is meant for {', '.join(cat_viewers)} but hidden from "
                    f"{', '.join(cat_hides)}; an allow would beat the hide, so it is private to "
                    "nobody but Vixen and admins. Open it by hand if that's wrong"
                )
                cat_viewers = []
            if c.private or lacks_view:
                a["private"] = True
                if cat_viewers:
                    kept = check_roles(cat_viewers, f"category {c.name}")
                    if kept:
                        a["private_to_roles"] = kept
            actions.append(a)
            ref = len(actions)
            everyday_steps(c.name, ref, set(c.deny_everyone), c.deny_roles)
            if c.hidden_from:
                hide_steps(c.name, c.hidden_from, ref)
            role_deny_steps(c.name, ref, c.deny_roles)
            if c.deny_everyone:
                actions.append(
                    {
                        "op": "set_channel_permissions",
                        "channel": c.name,
                        "ref_step": ref,
                        "target": "@everyone",
                        "deny": list(c.deny_everyone),
                    }
                )
        for ch in c.channels:
            channel_steps(ch, c.name, c, have is not None)
    for ch in bp.channels:
        channel_steps(ch, None)
    if held:
        # One line per role, and the way to an exact copy first.
        notes.insert(
            0,
            "Some roles can't be given back what @everyone lacks, because another role is "
            "denied it in the same place (a role allow beats a role deny). For an exact copy, "
            "take those permissions off @everyone in this server's Settings, then run the copy "
            "again.",
        )
        for (role, held_perms), places in held.items():
            notes.append(
                f"@{role} isn't given back {', '.join(held_perms)} in {len(places)} place(s) "
                f"({', '.join(places[:8])}{'...' if len(places) > 8 else ''}): stricter for them"
            )
    actions = merge_overwrite_steps(actions)
    if any(a["op"] == "create_role" for a in actions):
        notes.append(
            "new roles are added near the bottom of the role list; drag them if order matters"
        )
    return Compiled(actions, notes)


# ---------------------------------------------------------------------- exporting


def export(snap: dict) -> str:
    """A live server snapshot as blueprint YAML (roles below managed ones, and channels)."""
    from vixen.services.server_snapshot import Snapshot  # noqa: F401 (documentation)

    roles = []
    left_out_roles: list[str] = []
    for r in sorted(snap["roles"].values(), key=lambda r: -r["position"]):
        if r["name"] == "@everyone":
            continue
        if r["managed"]:
            left_out_roles.append(
                f"role {r['name']}: run by a bot or integration (e.g. server boosts), not by "
                "blueprints"
            )
            continue
        d: dict = {"name": r["name"]}
        if r["color"] not in ("#000000", "0"):
            d["color"] = r["color"]
        if r["hoist"]:
            d["hoist"] = True
        if r["mentionable"]:
            d["mentionable"] = True
        if r["perms"]:
            d["permissions"] = r["perms"]
        roles.append(d)
    everyone_id = next((rid for rid, r in snap["roles"].items() if r["name"] == "@everyone"), None)
    chans = snap["channels"]

    def private_to(c: dict) -> list[str]:
        ows = c.get("overwrites", {})
        if not _hidden(snap, c):
            return []
        out = []
        if everyone_id and "read_messages" not in snap["roles"][everyone_id]["perms"]:
            # A server that hides channels from @everyone: roles see channels through their
            # own server-wide View, unless the channel denies it to them. Copy that exactly.
            ev_ow = ows.get(f"role:{everyone_id}", {})
            # A channel that denies View to @everyone itself also takes away the View roles
            # have server-wide (the @everyone overwrite comes after server permissions).
            if "read_messages" not in ev_ow.get("allow", []) and "read_messages" not in ev_ow.get(
                "deny", []
            ):
                for rid, r in snap["roles"].items():
                    if rid == everyone_id or r["managed"] or "read_messages" not in r["perms"]:
                        continue
                    if "read_messages" in ows.get(f"role:{rid}", {}).get("deny", []):
                        continue
                    same = [
                        x
                        for x, o in snap["roles"].items()
                        if o["name"].lower() == r["name"].lower() and not o["managed"]
                    ]
                    if all(
                        "read_messages" in snap["roles"][x]["perms"]
                        and "read_messages" not in ows.get(f"role:{x}", {}).get("deny", [])
                        for x in same
                    ):
                        out.append(r["name"])
        for key, pair in ows.items():
            kind, _, rid = key.partition(":")
            if kind == "role" and rid != everyone_id and "read_messages" in pair["allow"]:
                role = snap["roles"].get(rid)
                if role and not role["managed"]:
                    # A blueprint names roles, so a name gets in only if every role with
                    # that name could see the channel (stricter when names repeat).
                    same = [
                        x
                        for x, r in snap["roles"].items()
                        if r["name"].lower() == role["name"].lower() and not r["managed"]
                    ]
                    if all(
                        "read_messages" in ows.get(f"role:{x}", {}).get("allow", []) for x in same
                    ):
                        out.append(role["name"])
                    else:
                        left_out.append(
                            f"#{c['name']}: another role named {role['name']} can't see it, so "
                            "the copy leaves that name out of who can see it (stricter)"
                        )
        return sorted(set(out))

    left_out: list[str] = list(left_out_roles)

    def hidden_from(c: dict) -> list[str]:
        """Roles hidden from `c`. Also fills c["_deny_everyone"] and c["_lock"] (a role
        deny the blueprint can't express: the copy is made private instead of open)."""
        c["_deny_everyone"], c["_lock"], c["_deny_roles"] = [], False, {}
        out = []
        for key, pair in c.get("overwrites", {}).items():
            kind, _, rid = key.partition(":")
            if kind == "member":
                if pair.get("deny"):
                    # Someone is kept out of something here; a blueprint can't name members,
                    # so the copy is made private rather than opened to them.
                    c["_lock"] = True
                    left_out.append(
                        f"#{c['name']}: a deny set for one member can't be copied, so the copy "
                        "is private to nobody but Vixen and admins (stricter)"
                    )
                else:
                    left_out.append(
                        f"#{c['name']}: an allow set for one member (the copy is stricter)"
                    )
            elif kind == "role" and rid != everyone_id and "read_messages" in pair["deny"]:
                role = snap["roles"].get(rid)
                if role and not role["managed"]:
                    out.append(role["name"])
                elif role:
                    # A bot's role can't be named in a blueprint: keep it out by making the
                    # copy private to nobody but Vixen and admins.
                    c["_lock"] = True
                    left_out.append(
                        f"#{c['name']}: hidden from the bot role {role['name']}, so the copy is "
                        "private to nobody but Vixen and admins (stricter)"
                    )
            if kind == "role" and rid != everyone_id and "read_messages" in pair["allow"]:
                role = snap["roles"].get(rid)
                if role and role["managed"]:
                    left_out.append(f"#{c['name']}: the bot role {role['name']} may see it")
            if kind == "role":
                # What the blueprint keys express: View allow/deny, and @everyone's Send deny.
                allow = set(pair["allow"]) - {"read_messages"}
                deny = set(pair["deny"]) - {"read_messages"}
                if rid == everyone_id and c["type"] == "text":
                    deny -= {"send_messages"}  # expressed as read_only
                who = snap["roles"].get(rid, {}).get("name", rid)
                if rid == everyone_id:
                    c["_deny_everyone"] = sorted(deny)  # kept as deny_everyone
                    if allow:
                        left_out.append(
                            f"#{c['name']}: @everyone allow {', '.join(sorted(allow))} "
                            "(the copy is stricter)"
                        )
                    continue
                if allow:
                    left_out.append(
                        f"#{c['name']}: {who} allow {', '.join(sorted(allow))} "
                        "(the copy is stricter)"
                    )
                role = snap["roles"].get(rid, {})
                if deny and not role.get("managed"):
                    # Roles that share a name are merged: the copy denies all of their denies.
                    key = next((k for k in c["_deny_roles"] if k.lower() == str(who).lower()), who)
                    c["_deny_roles"][key] = sorted(set(c["_deny_roles"].get(key, [])) | deny)
                elif deny:
                    c["_lock"] = True
                    left_out.append(
                        f"#{c['name']}: the bot role {who} deny {', '.join(sorted(deny))} "
                        "can't be copied, so the copy is private to nobody but Vixen and admins"
                    )
        return sorted(set(out))

    def channel(c: dict) -> dict:
        d: dict = {"name": c["name"]}
        if c["type"] == "voice":
            d["type"] = "voice"
        if c.get("topic"):
            d["topic"] = c["topic"]
        ev = c.get("overwrites", {}).get(f"role:{everyone_id}", {})
        if "send_messages" in ev.get("deny", []) and c["type"] != "voice":
            d["read_only"] = True
        if c.get("nsfw") and c["type"] in ("text", "voice"):
            d["nsfw"] = True
        h = hidden_from(c)
        if _hidden(snap, c) or c["_lock"]:
            d["private"] = True
            p = private_to(c) if _hidden(snap, c) and not c["_lock"] else []
            if p:
                d["private_to"] = p
        if h:
            d["hidden_from"] = h
        if c["_deny_roles"]:
            d["deny_roles"] = c["_deny_roles"]
        de = [n for n in c["_deny_everyone"] if not (n == "send_messages" and d.get("read_only"))]
        if de:
            d["deny_everyone"] = de
        return d

    by_pos = sorted(chans.items(), key=lambda kv: kv[1]["position"])
    categories = []
    for cid, c in by_pos:
        if c["type"] != "category":
            continue
        d = {"name": c["name"]}
        h = hidden_from(c)
        if _hidden(snap, c) or c["_lock"]:
            d["private"] = True
            p = private_to(c) if _hidden(snap, c) and not c["_lock"] else []
            if p:
                d["private_to"] = p
        if h:
            d["hidden_from"] = h
        if c["_deny_everyone"]:
            d["deny_everyone"] = c["_deny_everyone"]
        if c["_deny_roles"]:
            d["deny_roles"] = c["_deny_roles"]
        d["channels"] = [
            channel(x) for _, x in by_pos if x["category"] == cid and x["type"] in ("text", "voice")
        ]
        categories.append(d)
    loose = [
        channel(x) for _, x in by_pos if x["category"] is None and x["type"] in ("text", "voice")
    ]
    for c in chans.values():
        if c["type"] not in ("text", "voice", "category"):
            left_out.append(f"#{c['name']}: {c['type']} channels aren't in blueprints yet")

    def trim(items: list[dict], key, what: str, limit: int | None = None) -> list[dict]:
        seen: set = set()
        kept: list[dict] = []
        for d in items:
            k = key(d)
            if k in seen:
                left_out.append(f"{what} {d['name']!r}: a second one with the same name")
                continue
            if limit is not None and len(kept) >= limit:
                left_out.append(f"{what} {d['name']!r}: past the limit of {limit}")
                continue
            seen.add(k)
            kept.append(d)
        return kept

    roles = trim(roles, lambda d: d["name"].lower(), "role", MAX_ROLES)
    categories = trim(categories, lambda d: d["name"].lower(), "category", MAX_CATEGORIES)
    budget = [MAX_CHANNELS]

    def chan_trim(items: list[dict]) -> list[dict]:
        kept = trim(
            items,
            lambda d: (d.get("type", "text"), chan_key(d["name"], d.get("type", "text"))),
            "channel",
        )
        room = max(0, budget[0])
        for d in kept[room:]:
            left_out.append(f"channel {d['name']!r}: past the limit of {MAX_CHANNELS}")
        budget[0] -= len(kept[:room])
        return kept[:room]

    for d in categories:
        d["channels"] = chan_trim(d["channels"])
    loose = chan_trim(loose)
    out: dict = {"name": snap["name"]}
    if everyone_id:
        ev_perms = set(snap["roles"][everyone_id]["perms"])
        lacks = [p for p in EVERYDAY if p not in ev_perms]
        if lacks:
            out["everyone_lacks"] = lacks
    if roles:
        out["roles"] = roles
    if categories:
        out["categories"] = categories
    if loose:
        out["channels"] = loose
    body = yaml.safe_dump(out, sort_keys=False, allow_unicode=True, width=100)
    head = "".join(f"# Left out: {x}\n" for x in sorted(set(left_out)))
    head += (
        "# Not covered by blueprints: slowmode, voice user limit and bitrate, "
        "role and channel order, role icons.\n"
        "# Server settings not copied (set them by hand): verification level, explicit "
        "content filter, 2FA for moderators, AutoMod rules, onboarding, welcome screen.\n"
    )
    if everyone_id and "read_messages" not in snap["roles"][everyone_id]["perms"]:
        head += (
            "# Note: this server hides channels from @everyone server-wide; roles see "
            "channels through their own permissions, which a copy leaves out.\n"
        )
    text = head + body
    if len(text.encode("utf-8")) > MAX_BYTES:
        text = f"# Warning: larger than {MAX_BYTES} bytes; split it before applying.\n" + text
    return str(text)
