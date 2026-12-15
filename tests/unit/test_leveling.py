import random

from vixen.services import leveling as lv


def test_curve_matches_known_values():
    assert [lv.xp_to_next(i) for i in range(3)] == [100, 155, 220]
    assert lv.total_xp_for_level(3) == 475


def test_level_for_xp_boundaries():
    assert lv.level_for_xp(0) == 0
    assert lv.level_for_xp(99) == 0
    assert lv.level_for_xp(100) == 1
    assert lv.level_for_xp(254) == 1
    assert lv.level_for_xp(255) == 2
    assert lv.level_for_xp(-5) == 0


def test_progress():
    assert lv.progress(130) == (1, 30, 155)


def test_award_cooldown():
    rng = random.Random(1)
    assert lv.XP_MIN <= lv.award(None, 0, rng) <= lv.XP_MAX
    assert lv.award(0, 30, rng) == 0
    assert lv.award(0, 61, rng) > 0


def test_rewards_stack_and_replace():
    rewards = {5: 100, 10: 200, 20: 300}
    assert lv.reward_changes(12, rewards, [999]) == ({100, 200}, set())
    assert lv.reward_changes(12, rewards, [100, 999], stack=False) == ({200}, {100})
    assert lv.reward_changes(3, rewards, [300, 999]) == (set(), {300})
    assert lv.reward_changes(25, rewards, [100, 200, 300]) == (set(), set())


def test_bar():
    assert lv.bar(0, 100, 10) == "[----------]"
    assert lv.bar(50, 100, 10) == "[#####-----]"
    assert lv.bar(100, 100, 10) == "[##########]"
