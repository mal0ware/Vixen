"""Auto-moderation decisions, kept free of Discord objects so they can be tested.

Two layers:

1. **Native Discord AutoMod rules** (`native_rules`). Discord enforces these
   itself, so they keep working while Vixen is offline. Vixen only creates
   them. Keyword, invite-link and mention-spam rules go here.
2. **Vixen's own checks** (`MessageGuard`, `RaidGuard`) for what native
   AutoMod can't do: message-rate spam, repeated messages, link filtering with
   an allowlist, and join-rate raid alerts. These live in memory. After a
   restart they start empty, which is the safe failure: nothing is punished
   for messages Vixen never saw.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from urllib.parse import urlparse

INVITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord(?:app)?\.com/invite|discord\.gg|dsc\.gg)/[\w-]+",
    re.IGNORECASE,
)
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


@dataclass(frozen=True)
class AutomodConfig:
    max_messages: int = 6  # messages allowed in `window_s` before it counts as spam
    window_s: float = 8.0
    max_duplicates: int = 3  # identical messages in `duplicate_window_s`
    duplicate_window_s: float = 30.0
    max_mentions: int = 6  # user + role mentions in one message
    block_invites: bool = True
    block_links: bool = False  # when True, only `allowed_domains` may be linked
    allowed_domains: tuple[str, ...] = (
        "github.com",
        "youtube.com",
        "youtu.be",
        "wikipedia.org",
        "stackoverflow.com",
        "docs.python.org",
    )
    timeout_minutes: int = 10
    mute_s: float = 60.0  # delete-everything window after a burst
    raid_joins: int = 8  # joins in `raid_window_s` that trigger an alert
    raid_window_s: float = 30.0
    min_account_age_days: int = 3


@dataclass(frozen=True)
class Verdict:
    action: str  # "allow" | "delete" | "delete_timeout"
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.action == "allow"


ALLOW = Verdict("allow")


def domain_allowed(url: str, allowed: tuple[str, ...]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in allowed)


def content_reason(content: str, config: AutomodConfig) -> str:
    """Why this text alone is not allowed, or "". Rate and repeat rules need
    history and are not checked here, so this is also safe to run on an edit."""
    if config.block_invites and INVITE_RE.search(content):
        return "invite link"
    if config.block_links:
        for url in URL_RE.findall(content):
            if not domain_allowed(url, config.allowed_domains):
                return "link not on the allowed list"
    return ""


def normalise(text: str) -> str:
    return " ".join(text.lower().split())


@dataclass
class MessageGuard:
    """Checks one member's message against rate, duplicate, mention and link rules."""

    config: AutomodConfig = field(default_factory=AutomodConfig)
    _times: dict[tuple[int, int], deque] = field(default_factory=lambda: defaultdict(deque))
    _recent: dict[tuple[int, int], deque] = field(default_factory=lambda: defaultdict(deque))
    _muted_until: dict[tuple[int, int], float] = field(default_factory=dict)

    def check(
        self,
        guild_id: int,
        user_id: int,
        content: str,
        now: float,
        mention_count: int = 0,
        exempt: bool = False,
    ) -> Verdict:
        if exempt:
            return ALLOW
        c = self.config
        key = (guild_id, user_id)
        # After a spam burst, delete everything from that member for a short while.
        # This matters when Vixen can't time members out (no Moderate Members).
        if now < self._muted_until.get(key, 0):
            return Verdict("delete", "still cooling down after spam")

        if reason := content_reason(content, c):
            return Verdict("delete", reason)
        if mention_count > c.max_mentions:
            return Verdict("delete_timeout", f"{mention_count} mentions in one message")

        times = self._times[key]
        times.append(now)
        while times and now - times[0] > c.window_s:
            times.popleft()
        if len(times) > c.max_messages:
            times.clear()  # one timeout per burst, not one per message
            self._muted_until[key] = now + c.mute_s
            return Verdict(
                "delete_timeout", f"more than {c.max_messages} messages in {c.window_s:g}s"
            )

        text = normalise(content)
        if text:
            recent = self._recent[key]
            recent.append((now, text))
            while recent and now - recent[0][0] > c.duplicate_window_s:
                recent.popleft()
            if sum(1 for _, t in recent if t == text) >= c.max_duplicates:
                recent.clear()
                return Verdict("delete", "the same message repeated")
        return ALLOW

    def prune(self, now: float) -> None:
        """Drop members with no recent activity, so memory doesn't grow forever."""
        horizon = max(self.config.window_s, self.config.duplicate_window_s)
        for d in (self._times, self._recent):
            for key in [
                k
                for k, q in d.items()
                if not q or now - (q[-1][0] if isinstance(q[-1], tuple) else q[-1]) > horizon
            ]:
                del d[key]
        for key in [k for k, t in self._muted_until.items() if t <= now]:
            del self._muted_until[key]

    def forget(self, guild_id: int, user_id: int) -> None:
        self._times.pop((guild_id, user_id), None)
        self._recent.pop((guild_id, user_id), None)


@dataclass
class RaidGuard:
    """Counts joins per server and says when the rate looks like a raid."""

    config: AutomodConfig = field(default_factory=AutomodConfig)
    _joins: dict[int, deque] = field(default_factory=lambda: defaultdict(deque))
    _alerted_until: dict[int, float] = field(default_factory=dict)

    def on_join(self, guild_id: int, now: float) -> bool:
        """True once per raid window when joins pass the threshold."""
        joins = self._joins[guild_id]
        joins.append(now)
        while joins and now - joins[0] > self.config.raid_window_s:
            joins.popleft()
        if len(joins) >= self.config.raid_joins and now >= self._alerted_until.get(guild_id, 0):
            self._alerted_until[guild_id] = now + self.config.raid_window_s
            return True
        return False

    def active(self, guild_id: int, now: float) -> bool:
        """True while a raid alert is in effect; joins are then summarised, not welcomed."""
        return now < self._alerted_until.get(guild_id, 0)


def account_too_new(account_age_days: float, config: AutomodConfig) -> bool:
    return account_age_days < config.min_account_age_days


def native_rules(config: AutomodConfig, exempt_role_ids: list[int], alert_channel_id: int | None):
    """Discord AutoMod rule payloads (POST /guilds/{id}/auto-moderation/rules).

    Discord enforces these itself, so they work while Vixen is offline.
    https://discord.com/developers/docs/resources/auto-moderation
    """
    actions: list[dict] = [{"type": 1}]  # block the message
    if alert_channel_id:
        actions.append({"type": 2, "metadata": {"channel_id": str(alert_channel_id)}})
    common = {
        "event_type": 1,  # MESSAGE_SEND
        "enabled": True,
        "exempt_roles": [str(r) for r in exempt_role_ids][:20],  # Discord allows 20
        "actions": actions,
    }
    rules = [
        {
            **common,
            "name": "Vixen: mention spam",
            "trigger_type": 5,  # MENTION_SPAM
            "trigger_metadata": {
                "mention_total_limit": config.max_mentions,
                "mention_raid_protection_enabled": True,
            },
        },
        {
            **common,
            "name": "Vixen: spam",
            "trigger_type": 3,  # SPAM (Discord's own spam classifier)
            "trigger_metadata": {},
        },
    ]
    if config.block_invites:
        rules.append(
            {
                **common,
                "name": "Vixen: invite links",
                "trigger_type": 1,  # KEYWORD
                "trigger_metadata": {
                    "regex_patterns": [r"(discord\.gg|discord(app)?\.com/invite|dsc\.gg)/\S+"]
                },
            }
        )
    return rules
