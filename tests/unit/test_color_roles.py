import pytest

from vixen.services import color_roles as cr


def test_palette_is_unique_and_fits_one_message():
    names = [c.name for c in cr.PALETTE]
    assert len(names) == len(set(names))
    assert len(cr.PALETTE) + 1 <= cr.MAX_BUTTONS
    assert all(cr.is_colour_role(n) for n in names)
    assert all(0 <= c.value <= 0xFFFFFF for c in cr.PALETTE)


def test_custom_id_round_trip():
    assert cr.parse_custom_id(cr.custom_id_for(123)) == 123
    assert cr.parse_custom_id(cr.CLEAR_ID) == "clear"
    assert cr.parse_custom_id("something:else") is None
    assert cr.parse_custom_id(cr.CUSTOM_ID_PREFIX + "abc") is None


COLOURS = {10, 11, 12}


def test_pick_new_colour_replaces_old():
    add, remove = cr.plan_change({1, 10}, COLOURS, 11)
    assert add == {11} and remove == {10}


def test_pick_same_colour_toggles_off():
    assert cr.plan_change({1, 10}, COLOURS, 10) == (set(), {10})


def test_clear_removes_all_colours_only():
    assert cr.plan_change({1, 10, 12}, COLOURS, "clear") == (set(), {10, 12})


def test_first_pick_adds_only():
    assert cr.plan_change({1}, COLOURS, 12) == ({12}, set())


def test_unknown_role_is_rejected():
    with pytest.raises(ValueError):
        cr.plan_change({1}, COLOURS, 99)


def test_button_rows_layout():
    roles = [(100 + i, f"C{i}") for i in range(12)]
    rows = cr.button_rows(roles)
    buttons = [b for r in rows for b in r["components"]]
    assert len(buttons) == 13 and buttons[-1]["custom_id"] == cr.CLEAR_ID
    assert all(len(r["components"]) <= 5 for r in rows) and len(rows) <= 5
    with pytest.raises(ValueError):
        cr.button_rows([(i, "x") for i in range(25)])


def test_swatch_lines_use_role_mentions():
    assert cr.swatch_lines([(5, "Azure")]) == "<@&5>  Azure"
