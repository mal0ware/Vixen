"""Community store against an in-memory SQLite database (no Postgres needed)."""

import random
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from vixen.models import Base
from vixen.services import community_store as cs

pytest.importorskip("aiosqlite")

G, U = 111, 222
T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


async def test_config_defaults_and_updates(session):
    cfg = await cs.get_config(session, G)
    assert not cfg.automod_enabled and cfg.modlog_channel_id is None
    await cs.set_config(session, G, modlog_channel_id=5, automod_enabled=True)
    assert (await cs.get_config(session, G)).modlog_channel_id == 5
    with pytest.raises(ValueError):
        await cs.set_config(session, G, prefix="?")


async def test_case_numbers_count_per_server(session):
    a = await cs.add_case(session, G, "warn", U, 1, "spam")
    b = await cs.add_case(session, G, "warn", U, 1, None)
    c = await cs.add_case(session, 999, "ban", U, 1, "x")
    assert (a.case_no, b.case_no, c.case_no) == (1, 2, 1)
    assert [x.case_no for x in await cs.cases_for(session, G, U)] == [2, 1]
    assert await cs.count_recent(session, G, U, "warn", T0 - timedelta(days=365)) == 2


async def test_xp_cooldown_and_levels(session):
    rng = random.Random(0)
    row, gained, before = await cs.add_message_xp(session, G, U, T0, rng)
    assert gained > 0 and before == 0 and row.messages == 1
    row, gained, _ = await cs.add_message_xp(session, G, U, T0 + timedelta(seconds=30), rng)
    assert gained == 0 and row.messages == 2
    for i in range(1, 12):
        row, _, _ = await cs.add_message_xp(session, G, U, T0 + timedelta(minutes=2 * i), rng)
    assert row.level >= 1 and row.xp >= 100
    await cs.add_message_xp(session, G, 333, T0, rng)
    assert await cs.rank_of(session, G, row.xp) == 1
    assert [r.user_id for r in await cs.top_xp(session, G)] == [U, 333]


async def test_rewards(session):
    await cs.set_reward(session, G, 5, 100)
    await cs.set_reward(session, G, 10, 200)
    await cs.set_reward(session, G, 5, 150)
    assert await cs.rewards(session, G) == {5: 150, 10: 200}
    await cs.set_reward(session, G, 10, None)
    assert await cs.rewards(session, G) == {5: 150}
    with pytest.raises(ValueError):
        await cs.set_reward(session, G, 0, 1)


async def test_tickets(session):
    t1 = await cs.open_ticket(session, G, U, "help")
    t2 = await cs.open_ticket(session, G, U, None)
    assert (t1.number, t2.number) == (1, 2)
    t1.thread_id = 777
    await session.flush()
    assert (await cs.ticket_by_thread(session, 777)).id == t1.id
    await cs.close_ticket(session, t1, closed_by=1, now=T0)
    assert [t.number for t in await cs.open_tickets_for(session, G, U)] == [2]
    assert await cs.count_open_tickets(session, G) == 1
    assert await cs.count_open_tickets(session, 999) == 0


async def test_scheduled_posts_catch_up(session):
    once = await cs.schedule_post(session, G, 5, U, T0, content="hello")
    hourly = await cs.schedule_post(session, G, 5, U, T0, design="rules", repeat=timedelta(hours=1))
    stale = await cs.schedule_post(session, G, 5, U, T0 - timedelta(days=1), content="old")
    with pytest.raises(ValueError):
        await cs.schedule_post(session, G, 5, U, T0, content="a", design="b")

    # Vixen was offline for 5 hours and 10 minutes.
    now = T0 + timedelta(hours=5, minutes=10)
    results = {p.id: (run, late) for p, run, late in await cs.due_posts(session, now)}
    assert results[once.id] == (False, False)  # one-off far past its time: skipped
    assert results[stale.id] == (False, False)
    assert results[hourly.id] == (True, True)  # latest slot 10 min ago: runs once, late
    assert not once.enabled and once.skipped_runs == 1
    assert hourly.enabled and cs._aware(hourly.due_at) == T0 + timedelta(hours=6)
    # Nothing runs twice.
    assert await cs.due_posts(session, now) == []
    assert [p.id for p in await cs.posts_for_guild(session, G)] == [hourly.id]
    assert await cs.cancel_post(session, G, hourly.id)
    assert not await cs.cancel_post(session, 999, hourly.id)
