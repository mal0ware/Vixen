"""The journal cog: records only watched servers, never stalls, and only the owner reads it."""

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from vixen.models import Base, JournalEvent, JournalMessage, ServerSnapshot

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
    cog.keep_days, cog.retain_days = 30, 90
    cog.pending_snaps = {}
    cog.queue, cog.worker, cog.dropped = None, None, 0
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


def guild(gid=WATCHED):
    return SimpleNamespace(id=gid, name="Mal's server", member_count=1, roles=[], channels=[])


async def count(mk, model):
    async with mk() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


async def test_only_watched_servers_are_recorded(maker):
    cog = make_cog()
    await cog.on_message(message(WATCHED, 1))
    await cog.on_message(message(OTHER, 2))
    await cog.on_message(message(None, 3))  # a DM
    await cog.flush()
    assert await count(maker, JournalMessage) == 1


async def test_member_events_only_for_watched(maker):
    cog = make_cog()
    await cog.on_member_join(SimpleNamespace(id=5, guild=SimpleNamespace(id=WATCHED)))
    await cog.on_member_remove(SimpleNamespace(id=6, guild=SimpleNamespace(id=OTHER)))
    await cog.flush()
    assert await count(maker, JournalEvent) == 1


async def test_database_down_never_raises_or_blocks(monkeypatch):
    cog = make_cog()

    @asynccontextmanager
    async def broken():
        raise RuntimeError("db down")
        yield

    monkeypatch.setattr(jc, "get_session", broken)
    await cog.on_message(message(WATCHED))  # logged, not raised
    await asyncio.wait_for(cog.flush(), 2)


async def test_slow_database_never_stalls_the_listener(monkeypatch):
    cog = make_cog()
    gate = asyncio.Event()

    @asynccontextmanager
    async def slow():
        await gate.wait()
        yield None

    monkeypatch.setattr(jc, "get_session", slow)
    for i in range(5):
        await asyncio.wait_for(cog.on_message(message(WATCHED, i)), 0.5)
    cog.worker.cancel()


async def test_full_queue_drops_instead_of_growing(maker):
    cog = make_cog()
    cog.queue = asyncio.Queue(maxsize=3)
    cog.worker = asyncio.get_running_loop().create_future()  # a worker that never drains
    for i in range(10):
        await cog.on_message(message(WATCHED, i))
    assert cog.queue.qsize() == 3 and cog.dropped == 7
    cog.worker.cancel()


async def test_link_preview_updates_are_not_edits(maker):
    cog = make_cog()
    cog.keep_text = True
    await cog.on_message(message(WATCHED, 1, text="see https://x"))
    p = SimpleNamespace(guild_id=WATCHED, channel_id=11, message_id=1, data={"content": "x"})
    await cog.on_raw_message_edit(p)  # no edited_timestamp: an embed unfurl
    await cog.flush()
    assert await count(maker, JournalEvent) == 0
    p.data = {"content": "see https://x", "edited_timestamp": "2026-12-17T00:00:00"}
    await cog.on_raw_message_edit(p)  # same text: not a real edit
    await cog.flush()
    assert await count(maker, JournalEvent) == 0
    p.data = {"content": "changed", "edited_timestamp": "2026-12-17T00:00:00"}
    await cog.on_raw_message_edit(p)
    await cog.flush()
    assert await count(maker, JournalEvent) == 1


async def test_deleted_message_text_is_dropped(maker):
    cog = make_cog()
    await cog.on_message(message(WATCHED, 1, text="regret"))
    await cog.on_raw_message_delete(SimpleNamespace(guild_id=WATCHED, channel_id=11, message_id=1))
    await cog.flush()
    async with maker() as s:
        row = await s.get(JournalMessage, 1)
    assert row.deleted and row.content is None


def ch(name, g, cid=1, **kw):
    return SimpleNamespace(
        name=name,
        topic=kw.get("topic"),
        category_id=kw.get("category_id"),
        overwrites=kw.get("overwrites", {}),
        guild=g,
        id=cid,
    )


async def test_reorders_log_nothing_and_real_changes_snapshot_once(maker):
    cog = make_cog()
    g = guild()
    calls = []
    cog.snapshot_soon = lambda gg, delay=30: calls.append(gg.id)
    for _ in range(20):  # a reorder: only positions change
        await cog.on_guild_channel_update(ch("general", g), ch("general", g))
    await cog.flush()
    assert await count(maker, JournalEvent) == 0 and calls == []
    await cog.on_guild_channel_update(ch("general", g), ch("lobby", g))
    await cog.flush()
    assert await count(maker, JournalEvent) == 1 and calls == [WATCHED]


async def test_many_changes_give_one_snapshot(maker):
    cog = make_cog()
    g = guild()
    for _ in range(10):
        cog.snapshot_soon(g, delay=0.05)
    await asyncio.sleep(0.2)
    await cog.flush()
    assert await count(maker, ServerSnapshot) == 1


def test_change_detection():
    a = SimpleNamespace(
        name="general",
        topic="t",
        category_id=None,
        overwrites={1: discord.PermissionOverwrite(view_channel=False)},
    )
    b = SimpleNamespace(
        **dict(vars(a), overwrites={1: discord.PermissionOverwrite(view_channel=True)})
    )
    assert jc.channel_changes(a, b) == ["#general permissions changed"]
    r1 = SimpleNamespace(
        name="A", permissions=discord.Permissions(1), color=1, hoist=False, mentionable=False
    )
    r2 = SimpleNamespace(**dict(vars(r1), name="B"))
    assert jc.role_changes(r1, r2) == ["@A renamed to @B"]
    assert jc.role_changes(r1, SimpleNamespace(**vars(r1))) == []


# ---------------------------------------------------------------- !changes


class Ctx:
    def __init__(self, author, guild=None):
        self.dms, self.public = [], []
        dms = self.dms

        async def send(text, **kw):
            assert kw["allowed_mentions"].everyone is False
            dms.append(text)

        self.author = SimpleNamespace(id=author, send=send)
        self.guild = guild

    async def reply(self, text, **kw):
        self.public.append(text)

    async def send(self, text, **kw):
        self.public.append(text)


async def test_changes_is_silent_for_strangers(maker):
    cog = make_cog()
    ctx = Ctx(STRANGER, guild=guild())
    await jc.Journal.changes.callback(cog, ctx)
    assert ctx.dms == [] and ctx.public == []


async def test_changes_goes_to_dms_even_from_a_server(maker):
    cog = make_cog()
    g = guild()
    cog.bot.guilds = [g]
    ctx = Ctx(OWNER, guild=g)
    await jc.Journal.changes.callback(cog, ctx, 7)
    assert ctx.public == ["Sent to your DMs."]
    assert ctx.dms and "What changed in Mal's server" in ctx.dms[0]


async def test_changes_from_a_dm_covers_every_watched_server(maker):
    cog = make_cog()
    cog.bot.guilds = [guild(), guild(OTHER)]
    ctx = Ctx(OWNER)
    await jc.Journal.changes.callback(cog, ctx, 7)
    assert len(ctx.dms) == 1 and ctx.public == []


async def test_changes_in_unwatched_server_says_so_privately(maker):
    cog = make_cog()
    ctx = Ctx(OWNER, guild=guild(OTHER))
    await jc.Journal.changes.callback(cog, ctx)
    assert ctx.dms == ["No watched server there."] and ctx.public == []


async def test_report_quick_times_out(monkeypatch):
    cog = make_cog()
    monkeypatch.setattr(jc, "REPORT_TIMEOUT", 0.05)

    async def slow(g, days=7):
        await asyncio.sleep(5)

    cog.report = slow
    with pytest.raises(asyncio.TimeoutError):
        await cog.report_quick(guild())


def test_chunks_fit_discord():
    parts = jc.chunks("\n".join("x" * 300 for _ in range(30)))
    assert all(len(p) <= 1900 for p in parts) and len(parts) > 1
    assert jc.chunks("") == ["(empty)"]


def test_parse_ids():
    assert jc.parse_ids(" 1, 2,x,") == {1, 2}


async def test_text_is_not_stored_by_default(maker):
    cog = make_cog()
    await cog.on_message(message(WATCHED, 1, text="private words"))
    p = SimpleNamespace(
        guild_id=WATCHED,
        channel_id=11,
        message_id=1,
        data={"content": "edited words", "edited_timestamp": "2026-12-17T00:00:00"},
    )
    await cog.on_raw_message_edit(p)
    await cog.flush()
    async with maker() as s:
        row = await s.get(JournalMessage, 1)
    assert row.content is None  # neither the message nor the edit brought text in
    assert await count(maker, JournalEvent) == 1  # the edit itself is still logged


async def test_edit_after_delete_brings_no_text_back(maker):
    cog = make_cog()
    cog.keep_text = True
    await cog.on_message(message(WATCHED, 1, text="regret"))
    await cog.on_raw_message_delete(SimpleNamespace(guild_id=WATCHED, channel_id=11, message_id=1))
    p = SimpleNamespace(
        guild_id=WATCHED,
        channel_id=11,
        message_id=1,
        data={"content": "regret again", "edited_timestamp": "2026-12-17T00:00:00"},
    )
    await cog.on_raw_message_edit(p)
    await cog.flush()
    async with maker() as s:
        assert (await s.get(JournalMessage, 1)).content is None


async def test_hung_batch_is_given_up(monkeypatch):
    cog = make_cog()
    monkeypatch.setattr(jc, "BATCH_TIMEOUT", 0.05)

    @asynccontextmanager
    async def hung():
        await asyncio.sleep(10)
        yield None

    monkeypatch.setattr(jc, "get_session", hung)
    await cog.on_message(message(WATCHED, 1))
    await asyncio.wait_for(cog.flush(), 2)  # returns: the batch timed out and was dropped
