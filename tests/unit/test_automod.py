from vixen.services.automod import (
    AutomodConfig,
    MessageGuard,
    RaidGuard,
    account_too_new,
    domain_allowed,
    native_rules,
)


def test_invites_blocked():
    g = MessageGuard()
    for text in (
        "join discord.gg/abc",
        "https://discord.com/invite/xyz",
        "DISCORDAPP.COM/invite/q",
    ):
        assert g.check(1, 2, text, 0.0).action == "delete"
    assert g.check(1, 2, "discord.com is a website", 0.0).allowed


def test_rate_limit_times_out_once_per_burst():
    g = MessageGuard(AutomodConfig(max_messages=3, window_s=5))
    verdicts = [g.check(1, 2, f"m{i}", i * 0.5).action for i in range(5)]
    assert verdicts[:3] == ["allow"] * 3
    assert verdicts[3] == "delete_timeout"
    assert verdicts[4] == "delete"  # muted for a while after the burst
    assert g.check(1, 2, "later", 2.0 + g.config.mute_s + 1).allowed


def test_prune_drops_idle_members():
    g = MessageGuard()
    g.check(1, 2, "hello", 0.0)
    g.prune(1000.0)
    assert not g._times and not g._recent


def test_raid_active_window():
    r = RaidGuard(AutomodConfig(raid_joins=2, raid_window_s=10))
    r.on_join(1, 0)
    assert r.on_join(1, 1) and r.active(1, 5) and not r.active(1, 12)


def test_exempt_roles_capped_at_twenty():
    rules = native_rules(AutomodConfig(), list(range(30)), None)
    assert all(len(r["exempt_roles"]) == 20 for r in rules)


def test_rate_window_slides():
    g = MessageGuard(AutomodConfig(max_messages=2, window_s=5))
    assert all(g.check(1, 2, f"m{i}", i * 10.0).allowed for i in range(10))


def test_duplicates():
    g = MessageGuard(AutomodConfig(max_duplicates=3, max_messages=100))
    assert g.check(1, 2, "buy now", 0).allowed
    assert g.check(1, 2, "BUY  now", 1).allowed
    assert g.check(1, 2, "buy now", 2).action == "delete"


def test_users_and_servers_are_separate():
    g = MessageGuard(AutomodConfig(max_messages=1, window_s=10))
    assert g.check(1, 2, "a", 0).allowed
    assert g.check(1, 3, "a", 0).allowed
    assert g.check(9, 2, "a", 0).allowed


def test_exempt_and_mentions():
    g = MessageGuard(AutomodConfig(max_mentions=3))
    assert g.check(1, 2, "discord.gg/x", 0, exempt=True).allowed
    assert g.check(1, 2, "hi", 0, mention_count=4).action == "delete_timeout"


def test_link_allowlist():
    cfg = AutomodConfig(block_links=True, allowed_domains=("github.com",))
    g = MessageGuard(cfg)
    assert g.check(1, 2, "see https://github.com/x/y", 0).allowed
    assert g.check(1, 2, "see https://gist.github.com/x", 1).allowed
    assert g.check(1, 2, "see https://evil.example/x", 2).action == "delete"
    assert not domain_allowed("https://notgithub.com", ("github.com",))


def test_raid_alert_once_per_window():
    r = RaidGuard(AutomodConfig(raid_joins=3, raid_window_s=10))
    hits = [r.on_join(1, t) for t in (0, 1, 2, 3, 4)]
    assert hits == [False, False, True, False, False]
    assert [r.on_join(1, t) for t in (30, 31, 32)] == [False, False, True]


def test_account_age():
    assert account_too_new(1, AutomodConfig(min_account_age_days=3))
    assert not account_too_new(10, AutomodConfig(min_account_age_days=3))


def test_native_rules_shape():
    rules = native_rules(AutomodConfig(), [11], 99)
    names = {r["name"] for r in rules}
    assert {"Vixen: mention spam", "Vixen: spam", "Vixen: invite links"} == names
    for r in rules:
        assert r["exempt_roles"] == ["11"] and r["event_type"] == 1
        assert {"type": 2, "metadata": {"channel_id": "99"}} in r["actions"]
    assert len(native_rules(AutomodConfig(block_invites=False), [], None)) == 2
