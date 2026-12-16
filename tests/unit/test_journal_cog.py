"""The journal cog: records only watched servers, and only the owner can read it."""

import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from vixen.models import Base, JournalEvent, JournalMessage

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import cogs.journal as jc  # noqa: E402

pytest.importorskip("aiosqlite")

OWNER, STRANGER, WATCHED, OTHER = 111, 222, 900, 901


@pytest_asyncio.fixture
async def maker(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    mk = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def fake_session():
        async with mk() as s:
            yield s
            await s.commit()

    monkeypatch.setattr(jc, "get_session", fake_session)
    yield mk
    await engine.dispose()


def make_cog():
    cog = jc.Journal.__new__(jc.Journal)
    cog.bot = SimpleNamespace(guilds=[])
    cog.owner_id = OWNER
    cog.watched = {WATCHED}
    cog.keep_days = 30
    return cog


def message(gid, mid=1, author=5, text="hello"):
    return SimpleNamespace(
        id=mid,
        guild=SimpleNamespace(id=gid) if gid else None,
        channel=SimpleNamespace(id=11),
        author=SimpleNamespace(id=author, bot=False),
        created_at=datetime(2026, 12, 17, tzinfo=UTC),
        content=text,
    )


async def count(mk, model):
    async with mk() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


async def test_only_watched_servers_are_recorded(maker):
    cog = make_cog()
    await cog.on_message(message(WATCHED, 1))
    await cog.on_message(message(OTHER, 2))
    await cog.on_message(message(None, 3))  # a DM
    assert await count(maker, JournalMessage) == 1


async def test_member_events_only_for_watched(maker):
    cog = make_cog()
    m1 = SimpleNamespace(id=5, guild=SimpleNamespace(id=WATCHED))
    m2 = SimpleNamespace(id=6, guild=SimpleNamespace(id=OTHER))
    await cog.on_member_join(m1)
    await cog.on_member_remove(m2)
    assert await count(maker, JournalEvent) == 1


async def test_database_errors_never_raise(monkeypatch):
    cog = make_cog()

    @asynccontextmanager
    async def broken():
        raise RuntimeError("db down")
        yield

    monkeypatch.setattr(jc, "get_session", broken)
    await cog.on_message(message(WATCHED))  # logged, not raised


class Ctx:
    def __init__(self, author, guild=None):
        self.author = SimpleNamespace(id=author)
        self.guild = guild
        self.sent = []

    async def reply(self, text, **kw):
        self.sent.append(text)

    async def send(self, text, **kw):
        assert kw["allowed_mentions"].everyone is False
        self.sent.append(text)


async def test_changes_is_silent_for_strangers(maker):
    cog = make_cog()
    ctx = Ctx(STRANGER)
    await jc.Journal.changes.callback(cog, ctx)
    assert ctx.sent == []


async def test_changes_for_owner_reports(maker, monkeypatch):
    cog = make_cog()
    g = SimpleNamespace(id=WATCHED, name="Mal's server", member_count=1, roles=[], channels=[])
    cog.bot.guilds = [g]
    ctx = Ctx(OWNER)  # in a DM: every watched server
    await jc.Journal.changes.callback(cog, ctx, 7)
    assert ctx.sent and "What changed in Mal's server" in ctx.sent[0]


async def test_changes_in_unwatched_server_says_so(maker):
    cog = make_cog()
    ctx = Ctx(OWNER, guild=SimpleNamespace(id=OTHER))
    await jc.Journal.changes.callback(cog, ctx)
    assert ctx.sent == ["No watched server here."]


def test_chunks_fit_discord():
    parts = jc.chunks("\n".join("x" * 300 for _ in range(30)))
    assert all(len(p) <= 1900 for p in parts) and len(parts) > 1
    assert jc.chunks("") == ["(empty)"]


def test_parse_ids():
    assert jc.parse_ids(" 1, 2,x,") == {1, 2}
