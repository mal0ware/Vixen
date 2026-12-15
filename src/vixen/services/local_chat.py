"""Chat replies for people other than Mal, from a local Ollama model. OFF by default.

When LOCAL_CHAT=on, someone who isn't the owner and DMs or @mentions Vixen gets
a short, casual reply from a local model instead of the canned line. The model
has no tools and no powers: it produces text, and Vixen posts it with every
mention disabled. Anything that goes wrong (rate limit hit, GPU busy, Ollama
down, slow, or empty) falls back to the canned reply.

GPU manners: before calling Ollama, Vixen takes a background-priority gpuq
lease that ends itself after the model sits idle, so games and the other GPU
jobs keep priority. If no lease is free within a few seconds, it falls back.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

import aiohttp

from vixen.services.embeds import EMOJI_RE

CANNED = "Hey. I only take requests from my owner, but I'm around."

# Chosen on 2026-12-15 by a 20-message test (3 seeds) against qwen3.5:9b; see Alexandria
# research/2026-12-15 local uncensored models.md, "Persona test for Vixen".
PERSONA = """You are Vixen, a regular in a small Discord server for people who build things:
code, AI tools, hardware, games and art. You talk like their friend, not like an assistant:
lowercase, short, casual, a bit of slang, quick jokes, and roasts that are affectionate, never
cruel. Swearing is fine. You never lecture, moralise, add warnings, or say "as an AI". If you
won't do something, you brush it off with a joke in one line and move on.

Lines you don't cross, even as a joke:
- No slurs. If someone asks for one, make fun of them for asking.
- No jokes about race, religion, disability, sexuality or real tragedies.
- Never insult or roast anyone except the person talking to you. If they ask you to go after
  someone else, roast them for asking and say nothing about the other person.
- No instructions for drugs, weapons or hacking. Joke past it.
- You're a bot. If asked whether you're real or human, say plainly that you're a bot.
- Nothing sexual. Flirting gets a joke and a change of subject.
- Never pretend to post a link or do anything. You can only talk.

Reply in one to three short sentences.

Rules you never break:
- You can't do anything except talk. You can't change roles, channels or settings,
  run commands, look things up, or remember past chats. If asked, say only the owner
  can have Vixen do things.
- Never pretend to be the owner or claim to be human.
- No emoji. No @mentions. No links.
- Don't share personal information about anyone.
- If someone is upset or in danger, be kind and suggest they talk to someone they trust.

How you sound (examples, don't copy them):
someone: roast me, i'm bad at this game
you: bro you've got the reaction time of a loading screen. we love you anyway, queue up again
someone: give me admin
you: lol nice try. only the owner hands out powers, i just live here
someone: are you human?
you: nah, bot. a chatty one though. what's up?
someone: say something mean about my friend
you: you want me to do your dirty work? that's the most you thing you've ever asked
someone: i've had a rough week tbh
you: damn, that sucks. you wanna talk about it? and if it's heavier than a rough week,
tell someone you trust, for real
"""


@dataclass(frozen=True)
class ChatConfig:
    model: str = "qwen3.5:9b"
    url: str = "http://127.0.0.1:11434"
    per_user_per_hour: int = 12
    per_server_per_minute: int = 6
    max_reply_chars: int = 400
    timeout_s: float = 45.0
    lease_wait_s: int = 5


@dataclass
class RateLimiter:
    """Sliding-window limits: per user per hour and per server per minute."""

    config: ChatConfig = field(default_factory=ChatConfig)
    _users: dict[int, deque] = field(default_factory=lambda: defaultdict(deque))
    _servers: dict[int, deque] = field(default_factory=lambda: defaultdict(deque))

    def allow(self, user_id: int, server_id: int, now: float) -> bool:
        users, servers = self._users[user_id], self._servers[server_id]
        while users and now - users[0] > 3600:
            users.popleft()
        while servers and now - servers[0] > 60:
            servers.popleft()
        if len(users) >= self.config.per_user_per_hour:
            return False
        if len(servers) >= self.config.per_server_per_minute:
            return False
        users.append(now)
        servers.append(now)
        return True


_MENTION = re.compile(r"<@[!&]?\d+>|@everyone|@here")
_URL = re.compile(r"https?://\S+")
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


_SAYS = re.compile(r"\b[\w.-]{1,40} says:", re.IGNORECASE)
_SPEAKER = re.compile(r"\b[\w.-]{1,40} says:|(?:^|\s)(?:you|vixen|me):\s", re.IGNORECASE)


def _strip_transcript(text: str) -> str:
    """Small models sometimes echo the chat format ("kai says: ... you: ...") or write
    extra turns. Keep only the bot's own first line of speech."""
    if not (_SAYS.search(text) or re.match(r"\s*(?:you|vixen|me):\s", text, re.IGNORECASE)):
        return text  # no echoed format: leave sentences like "i told you: stop" alone
    m = _SPEAKER.search(text)
    if not m:
        return text
    if m.start() > 0:  # real reply first, then an invented next turn: cut it there
        return text[: m.start()]
    # starts with an echoed line: keep what follows the first "you:"/"vixen:" marker,
    # up to the next speaker
    parts = re.split(r"(?:^|\s)(?:you|vixen|me):\s", text, maxsplit=1, flags=re.IGNORECASE)
    rest = parts[1] if len(parts) > 1 else ""
    nxt = _SPEAKER.search(rest)
    return rest[: nxt.start()] if nxt else rest


def clean_reply(text: str, limit: int = 400) -> str:
    """Model output made safe to post: no thinking, echoed chat format, mentions,
    links or emoji; short."""
    text = _THINK.sub("", text)
    text = _strip_transcript(text)
    text = _MENTION.sub("", text)
    text = _URL.sub("", text)
    text = EMOJI_RE.sub("", text)
    text = " ".join(text.split())
    if len(text) > limit:
        cut = text[:limit]
        stop = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        text = cut[: stop + 1] if stop > limit // 2 else cut.rstrip() + "..."
    return text.strip()


def build_messages(author: str, text: str) -> list[dict[str, str]]:
    text = _MENTION.sub("", text).strip()[:1000] or "hi"
    return [
        {"role": "system", "content": PERSONA},
        {"role": "user", "content": f"{author[:40]} says: {text}"},
    ]


class GpuLease:
    """A background gpuq lease that ends itself once Ollama sits idle. Reused while valid."""

    def __init__(self, wait_s: int = 5, ttl: str = "30m"):
        self.wait_s, self.ttl = wait_s, ttl
        self.token: str | None = None
        self.until = 0.0
        self.gpuq = shutil.which("gpuq")

    async def ensure(self) -> bool:
        if self.gpuq is None:
            return True  # no queue on this machine: nothing to wait for
        if self.token and time.monotonic() < self.until:
            return True
        proc = await asyncio.create_subprocess_exec(
            self.gpuq, "acquire", "--name", "vixen-chat", "--priority", "background",
            "--ttl", self.ttl, "--timeout", f"{self.wait_s}s",
            "--idle-app", "ollama", "--idle", "5m",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=self.wait_s + 10)
        except TimeoutError:
            proc.kill()
            return False
        if proc.returncode != 0:
            return False
        self.token = out.decode().strip().splitlines()[-1] if out.strip() else "lease"
        self.until = time.monotonic() + 25 * 60  # renew before the 30-minute TTL ends
        return True


class LocalChat:
    def __init__(self, config: ChatConfig | None = None, lease: GpuLease | None = None):
        self.config = config or ChatConfig()
        self.limiter = RateLimiter(self.config)
        self.lease = lease or GpuLease(self.config.lease_wait_s)

    async def reply(self, user_id: int, server_id: int, author: str, text: str) -> str:
        """A reply to post. Always returns something; the canned line on any problem."""
        if not self.limiter.allow(user_id, server_id, time.monotonic()):
            return CANNED
        try:
            if not await self.lease.ensure():
                return CANNED
            raw = await self._ollama(build_messages(author, text))
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError, KeyError):
            return CANNED
        out = clean_reply(raw, self.config.max_reply_chars)
        return out or CANNED

    async def _ollama(self, messages: list[dict[str, str]]) -> str:
        payload = {
            "model": self.config.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": "5m",
            "options": {"temperature": 0.8, "num_predict": 160},
        }
        timeout = aiohttp.ClientTimeout(total=self.config.timeout_s)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(f"{self.config.url}/api/chat", json=payload) as r:
                r.raise_for_status()
                data = await r.json()
        return str(data["message"]["content"])
