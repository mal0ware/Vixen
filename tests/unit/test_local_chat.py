from unittest.mock import AsyncMock

import aiohttp
import pytest

from vixen.services import local_chat as lc


def test_rate_limits():
    r = lc.RateLimiter(lc.ChatConfig(per_user_per_hour=2, per_server_per_minute=3))
    assert r.allow(1, 9, 0) and r.allow(1, 9, 1)
    assert not r.allow(1, 9, 2)  # user over the hour limit
    assert r.allow(2, 9, 3)
    assert not r.allow(3, 9, 4)  # server over the minute limit
    assert r.allow(3, 9, 70)  # minute window passed
    assert r.allow(1, 9, 3700)  # hour window passed


def test_clean_reply_strips_risky_bits():
    raw = "<think>plan</think>Sure \U0001f600 @everyone <@123> see https://x.y ok."
    assert lc.clean_reply(raw) == "Sure see ok."
    long = "One sentence here. " * 40
    out = lc.clean_reply(long, 100)
    assert len(out) <= 100 and out.endswith(".")


def test_clean_reply_drops_echoed_chat_format():
    echoed = "kai says: roast me you: bro your aim is buffering. queue again"
    assert lc.clean_reply(echoed) == "bro your aim is buffering. queue again"
    extra_turn = "nah, bot. what's up? lia says: are you sure? you: yes"
    assert lc.clean_reply(extra_turn) == "nah, bot. what's up?"
    assert (
        lc.clean_reply("jules says: give me admin vixen: lol nice try. jules says: pls")
        == "lol nice try."
    )
    assert lc.clean_reply("plain reply, nothing to strip.") == "plain reply, nothing to strip."
    assert (
        lc.clean_reply("i told you: stop camping that corner")
        == "i told you: stop camping that corner"
    )
    assert lc.clean_reply("you: lol nice try") == "lol nice try"
    # nothing of its own: empty, so the caller falls back to the canned line
    assert lc.clean_reply("kai says: hi") == ""


def test_default_model_is_the_normal_build():
    assert lc.ChatConfig().model == "qwen3.5:9b"


def test_messages_have_persona_and_no_mentions():
    msgs = lc.build_messages("alex", "<@1> hey @everyone")
    assert msgs[0]["role"] == "system" and "can't do anything except talk" in msgs[0]["content"]
    assert msgs[1]["content"] == "alex says: hey"


class Lease:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, 0

    async def ensure(self):
        self.calls += 1
        return self.ok


async def test_reply_uses_model_and_cleans():
    chat = lc.LocalChat(lc.ChatConfig(), Lease())
    chat._ollama = AsyncMock(return_value="Hey there <@5>, nice build.")
    assert await chat.reply(1, 2, "alex", "look at my pc") == "Hey there , nice build."


@pytest.mark.parametrize(
    "problem",
    [TimeoutError(), aiohttp.ClientError(), KeyError("message"), ValueError("bad json")],
)
async def test_any_failure_falls_back(problem):
    chat = lc.LocalChat(lc.ChatConfig(), Lease())
    chat._ollama = AsyncMock(side_effect=problem)
    assert await chat.reply(1, 2, "a", "hi") == lc.CANNED


async def test_no_gpu_lease_or_rate_limit_falls_back_without_calling_model():
    busy = lc.LocalChat(lc.ChatConfig(), Lease(ok=False))
    busy._ollama = AsyncMock()
    assert await busy.reply(1, 2, "a", "hi") == lc.CANNED
    busy._ollama.assert_not_awaited()
    limited = lc.LocalChat(lc.ChatConfig(per_user_per_hour=0), Lease())
    limited._ollama = AsyncMock()
    assert await limited.reply(1, 2, "a", "hi") == lc.CANNED
    limited._ollama.assert_not_awaited()


async def test_empty_model_output_falls_back():
    chat = lc.LocalChat(lc.ChatConfig(), Lease())
    chat._ollama = AsyncMock(return_value="<think>x</think> \U0001f600")
    assert await chat.reply(1, 2, "a", "hi") == lc.CANNED


def test_off_by_default():
    from vixen.config import Settings

    assert Settings(_env_file=None).local_chat == "off"
