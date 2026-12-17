"""End to end: for every member (every mix of roles), a copied channel never lets them do
more than the source channel did.

A small model of Discord's permission order computes effective permissions in the source
(from its snapshot) and in the copy (by playing the compiled plan's steps onto an empty
channel on a fresh server). Member-specific overwrites are left out of the model; the
copy handles those by being stricter, which the check below allows.
"""

import itertools
import sys

import pytest

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_claude_refusals as t
from vixen.services import blueprint as bp

cb = t.cb
# A realistic default @everyone: everyday permissions, no powers (with Administrator in
# it, every member could do everything in both servers and the check would prove nothing).
FULL = {"read_messages", "mention_everyone", "create_instant_invite", "change_nickname"} | {
    p for p in bp.EVERYDAY if cb.grantable(p)
}
assert "administrator" not in FULL
ALIAS = {"view_channel": "read_messages", "use_external_emojis": "external_emojis"}
ROLES = {
    "Member": {"send_messages", "connect"},
    "Staff": {"send_messages"},
    "Muted": set(),
    "Reader": {"read_messages", "send_messages"},  # sees channels on a gated server
}


def norm(names):
    return {ALIAS.get(n, n) for n in names}


def effective(member_roles, role_perms, everyone_perms, overwrites):
    """Discord's order: server perms, @everyone overwrite, then all role overwrites (allows
    win over denies across roles). Returns what the member can do in the channel."""
    base = set(everyone_perms)
    for r in member_roles:
        base |= role_perms.get(r, set())
    if "administrator" in base:
        return set(FULL)
    allow, deny = overwrites.get("@everyone", (set(), set()))
    base = (base - deny) | allow
    r_allow, r_deny = set(), set()
    for r in member_roles:
        a, d = overwrites.get(r, (set(), set()))
        r_allow |= a
        r_deny |= d
    base = (base - r_deny) | r_allow
    return base if "read_messages" in base else set()


def source_snapshot(everyone, overwrites):
    roles = {
        str(i + 2): {
            "name": n,
            "position": 3 - i,
            "color": "#000000",
            "hoist": False,
            "mentionable": False,
            "managed": False,
            "perms": sorted(p),
        }
        for i, (n, p) in enumerate(ROLES.items())
    }
    ids = {r["name"]: rid for rid, r in roles.items()}
    ows = {}
    for who, (allow, deny) in overwrites.items():
        key = "role:1" if who == "@everyone" else (f"role:{ids[who]}" if who in ids else who)
        ows[key] = {"allow": sorted(allow), "deny": sorted(deny)}
    snap = tb.snapshot(roles=roles, channels={"11": tb.ch("room", overwrites=ows)})
    snap["roles"]["1"]["perms"] = sorted(everyone)
    return snap


def copy_overwrites(actions):
    """Play the plan's steps for the one channel onto an empty overwrite map."""
    ows: dict[str, tuple[set, set]] = {}
    create = next(i for i, a in enumerate(actions, 1) if a["op"] == "create_text_channel")
    a = actions[create - 1]
    if a.get("private") or a.get("private_to_roles"):
        ows["@everyone"] = (set(), {"read_messages"})
        for r in a.get("private_to_roles", []):
            ows[r] = ({"read_messages"}, set())
    for s in actions:
        if s["op"] != "set_channel_permissions" or s.get("ref_step") != create:
            continue
        allow, deny = ows.get(s["target"], (set(), set()))
        add_a, add_d = norm(s.get("allow", [])), norm(s.get("deny", []))
        ows[s["target"]] = ((allow - add_d) | add_a, (deny - add_a) | add_d)
    return ows


def copy_role_perms(actions):
    perms = {}
    for a in actions:
        if a["op"] == "create_role":
            perms[a["name"]] = norm(a.get("permissions", []))
    return perms


CHANNELS = {
    "plain": {},
    "muted": {"Muted": (set(), {"send_messages"})},
    "read_only": {"@everyone": (set(), {"send_messages"})},
    "private_staff": {"@everyone": (set(), {"read_messages"}), "Staff": ({"read_messages"}, set())},
    "private_staff_muted": {
        "@everyone": (set(), {"read_messages"}),
        "Staff": ({"read_messages"}, set()),
        "Muted": (set(), {"send_messages", "add_reactions"}),
    },
    "staff_reads_only": {
        "@everyone": (set(), {"read_messages"}),
        "Staff": ({"read_messages"}, {"send_messages"}),
    },
    "hidden_from_member": {"Member": (set(), {"read_messages"})},
    "one_member_blocked": {"member:9": (set(), {"read_messages", "send_messages"})},
    "staff_can_post_in_read_only": {
        "@everyone": (set(), {"send_messages"}),
        "Staff": ({"send_messages"}, set()),
    },
}
EVERYONE = {
    "default": FULL,
    "verify_to_chat": FULL - {"send_messages", "connect"},
    "gated": FULL - {"read_messages"},  # channels hidden from @everyone server-wide
}


@pytest.mark.parametrize("everyone_kind", sorted(EVERYONE))
@pytest.mark.parametrize("channel_kind", sorted(CHANNELS))
def test_copy_is_never_more_open_for_anyone(everyone_kind, channel_kind):
    everyone = EVERYONE[everyone_kind]
    overwrites = CHANNELS[channel_kind]
    src = source_snapshot(everyone, overwrites)
    target = tb.snapshot()
    target["roles"]["1"]["perms"] = sorted(FULL)  # a fresh server's @everyone
    out = bp.compile_plan(bp.parse(bp.export(src)), target, grantable=cb.grantable)
    copy_ows = copy_overwrites(out.actions)
    copy_roles = copy_role_perms(out.actions)
    src_ows = {k: (set(v[0]), set(v[1])) for k, v in overwrites.items() if ":" not in k}
    for n in range(len(ROLES) + 1):
        for member in itertools.combinations(ROLES, n):
            before = effective(member, ROLES, everyone, src_ows)
            after = effective(member, copy_roles, FULL, copy_ows)
            extra = after - before
            assert not extra, (
                f"{channel_kind}/{everyone_kind}: a member with {member or 'no roles'} "
                f"gains {sorted(extra)} in the copy"
            )


# ---------------------------------------------------------------- channels inside categories

PRIV_STAFF = {"@everyone": (set(), {"read_messages"}), "Staff": ({"read_messages"}, set())}
MUTED = {"Muted": (set(), {"send_messages"})}
CATEGORY_CASES = {
    "private_cat_synced": (PRIV_STAFF, PRIV_STAFF),
    "private_cat_unsynced_hides_member": (PRIV_STAFF, {"Member": (set(), {"read_messages"})}),
    "private_cat_muted_synced": ({**PRIV_STAFF, **MUTED}, {**PRIV_STAFF, **MUTED}),
    "public_cat_muted_synced": (MUTED, MUTED),
    "read_only_cat_staff_posts": (
        {"@everyone": (set(), {"send_messages"})},
        {"@everyone": (set(), {"send_messages"}), "Staff": ({"send_messages"}, set())},
    ),
}


def category_snapshot(everyone, cat_ows, chan_ows):
    snap = source_snapshot(everyone, {})
    ids = {r["name"]: rid for rid, r in snap["roles"].items()}

    def ows(d):
        out = {}
        for who, (allow, deny) in d.items():
            key = "role:1" if who == "@everyone" else f"role:{ids[who]}"
            out[key] = {"allow": sorted(allow), "deny": sorted(deny)}
        return out

    snap["channels"] = {
        "10": tb.ch("Area", "category", overwrites=ows(cat_ows)),
        "11": tb.ch("room", category="10", position=1, overwrites=ows(chan_ows)),
    }
    return snap


@pytest.mark.parametrize("everyone_kind", sorted(EVERYONE))
@pytest.mark.parametrize("case", sorted(CATEGORY_CASES))
def test_channels_in_categories_are_never_more_open(everyone_kind, case):
    """The copied channel is modelled at its most open: as if Discord's cache showed none
    of the category's denies when it was created (it keeps only those, never allows)."""
    everyone = EVERYONE[everyone_kind]
    cat_ows, chan_ows = CATEGORY_CASES[case]
    src = category_snapshot(everyone, cat_ows, chan_ows)
    target = tb.snapshot()
    target["roles"]["1"]["perms"] = sorted(FULL)
    out = bp.compile_plan(bp.parse(bp.export(src)), target, grantable=cb.grantable)
    copy_ows = copy_overwrites(out.actions)
    copy_roles = copy_role_perms(out.actions)
    src_ows = {k: (set(v[0]), set(v[1])) for k, v in chan_ows.items()}
    for n in range(len(ROLES) + 1):
        for member in itertools.combinations(ROLES, n):
            before = effective(member, ROLES, everyone, src_ows)
            after = effective(member, copy_roles, FULL, copy_ows)
            extra = after - before
            assert not extra, (
                f"{case}/{everyone_kind}: a member with {member or 'no roles'} "
                f"gains {sorted(extra)} in the copy"
            )
