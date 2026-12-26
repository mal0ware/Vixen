"""An edit must not slip a blocked link past auto-moderation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from cogs import community

from vixen.services import automod as am


@pytest.mark.parametrize(
    ("text", "block_links", "reason"),
    [
        ("join discord.gg/abc", False, "invite link"),
        ("see https://example.com", True, "link not on the allowed list"),
        ("see https://example.com", False, ""),
        ("see https://github.com/x", True, ""),
    ],
)
def test_content_reason(text, block_links, reason):
    assert am.content_reason(text, am.AutomodConfig(block_links=block_links)) == reason


def _cog(automod_enabled: bool):
    return SimpleNamespace(
        config=AsyncMock(
            return_value=SimpleNamespace(automod_enabled=automod_enabled, block_links=False)
        ),
        _deleted_by_me=set(),
        record_case=AsyncMock(),
    )


def _message(content: str, moderator: bool = False):
    author = MagicMock(spec=discord.Member)
    author.id = 5
    message = MagicMock()
    message.id, message.content, message.author = 9, content, author
    message.channel.permissions_for.return_value = SimpleNamespace(manage_messages=moderator)
    message.delete = AsyncMock()
    return message


@pytest.mark.parametrize(
    ("enabled", "moderator", "content", "removed"),
    [
        (True, False, "now discord.gg/abc", True),
        (True, True, "now discord.gg/abc", False),
        (False, False, "now discord.gg/abc", False),
        (True, False, "fixed a typo", False),
    ],
)
async def test_edited_message(monkeypatch, enabled, moderator, content, removed):
    monkeypatch.setattr(community, "get_settings", lambda: SimpleNamespace(owner_user_id=1))
    cog, message = _cog(enabled), _message(content, moderator)
    assert await community.Community.remove_bad_edit(cog, message) is removed
    assert message.delete.await_count == int(removed)
    assert cog.record_case.await_count == int(removed)
