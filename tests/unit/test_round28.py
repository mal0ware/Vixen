"""Review round 28: a hand-written blueprint's hides hold for every member, even one who also
has a role the channel is meant for."""

import itertools
import sys

import pytest

sys.path.insert(0, ".")
import tests.unit.test_blueprint as tb
import tests.unit.test_copy_never_more_open as e
from vixen.services import blueprint as bp

ROLES = ["Staff", "Muted", "Member"]
BLUEPRINTS = {
    "category_hide_meets_channel_private_to": (
        "categories: [{name: Ops, hidden_from: [Muted], "
        "channels: [{name: room, private_to: [Staff]}]}]"
    ),
    "channel_private_to_and_hidden_from": (
        "channels: [{name: room, private_to: [Staff], hidden_from: [Muted]}]"
    ),
    "private_to_and_view_deny_role": (
        "channels: [{name: room, private_to: [Staff], deny_roles: {Muted: [view_channel]}}]"
    ),
    "category_private_to_and_hidden_from": (
        "categories: [{name: Ops, private_to: [Staff], hidden_from: [Muted], "
        "channels: [{name: room}]}]"
    ),
}


@pytest.mark.parametrize("case", sorted(BLUEPRINTS))
def test_hidden_roles_never_see_it(case):
    text = "name: x\nroles: [{name: Staff}, {name: Muted}, {name: Member}]\n" + BLUEPRINTS[case]
    target = tb.snapshot()
    target["roles"]["1"]["perms"] = sorted(e.FULL)
    out = bp.compile_plan(bp.parse(text), target)
    ows = e.copy_overwrites(out.actions)
    for n in range(1, len(ROLES) + 1):
        for member in itertools.combinations(ROLES, n):
            if "Muted" in member:
                seen = e.effective(member, {}, e.FULL, ows)
                assert "read_messages" not in seen, (case, member, ows)
    assert any("an allow would beat the hide" in note for note in out.notes)
