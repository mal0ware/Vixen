"""Architect phase 4: scheduled posts, server events and reminders, each on approval.

Database writes go to in-memory SQLite.
"""

import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, ".")
import tests.unit.test_claude_refusals as t
import tests.unit.test_claude_undo as tu
from vixen.models import Base, Reminder, ScheduledPost

cb = t.cb
MANAGED, OWNER = t.MANAGED, t.OWNER
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

pytest.importorskip("aiosqlite")


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    mk = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with mk() as s:
            yield s
            await s.commit()

    monkeypatch.setattr(cb, "get_session", session)
    yield mk
    await engine.dispose()


async def rows(mk, model):
    async with mk() as s:
        return list((await s.execute(select(model))).scalars().all())


# ---------------------------------------------------------------- times


@pytest.mark.parametrize(
    "text,delta",
    [
        ("in 30m", timedelta(minutes=30)),
        ("2h", timedelta(hours=2)),
        ("in 3 days", timedelta(days=3)),
        ("1w", timedelta(weeks=1)),
    ],
)
def test_relative_times(text, delta):
    assert cb.parse_when(text, NOW) == NOW + delta


def test_iso_times_default_to_utc():
    assert cb.parse_when("2026-12-20T18:00", NOW) == datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
    assert cb.parse_when("2026-12-20T18:00Z", NOW).tzinfo is not None
    assert cb.parse_when("2026-12-20T19:00+01:00", NOW) == datetime(2026, 12, 20, 18, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "text", ["2026-12-01T00:00Z", "in 0m", "in 400 days", "tomorrow-ish", "2026-13-40"]
)
def test_bad_times_are_refused(text):
    with pytest.raises(ValueError):
        cb.parse_when(text, NOW)


# ---------------------------------------------------------------- scheduled posts


async def test_schedule_post_previews_and_can_be_undone(tmp_path, db):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    a = await cog.pin(
        g,
        {
            "op": "schedule_post",
            "channel": "general",
            "content": "Movie night!",
            "at": "in 2h",
            "every": "1w",
        },
    )
    line = cog.describe(a)
    assert "posts publicly at" in line and "then every 1w" in line and "UTC" in line
    out = await cog.apply(cb.Pending(MANAGED, [a], generation=cog.generation))
    assert out[0].startswith("1. ok")
    (post,) = await rows(db, ScheduledPost)
    assert post.channel_id == g.channels[3].id and post.enabled and post.content == "Movie night!"
    _, out = await tu.undo(cog)
    assert out[0].startswith("1. ok")
    (post,) = await rows(db, ScheduledPost)
    assert not post.enabled


@pytest.mark.parametrize(
    "a,why",
    [
        ({"op": "schedule_post", "channel": "rules", "content": "x", "at": "in 1h"}, "rules"),
        ({"op": "schedule_post", "channel": "general", "content": "x", "at": "yesterday"}, "time"),
        (
            {
                "op": "schedule_post",
                "channel": "general",
                "content": "x",
                "at": "in 1h",
                "every": "1m",
            },
            "10 minutes",
        ),
        (
            {
                "op": "schedule_post",
                "channel": "general",
                "content": "party \U0001f389",
                "at": "in 1h",
            },
            "emoji",
        ),
    ],
)
async def test_schedule_post_refusals(tmp_path, db, a, why):
    cog = t.make_cog(tmp_path)
    problem = cb.plan_problem([a])
    if problem:
        assert why in problem
        return
    out = await t.run(cog, [a])
    assert "FAILED" in out[0] and why in out[0]


async def test_a_time_that_passed_before_approve_is_refused(tmp_path, db, monkeypatch):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    a = await cog.pin(
        g, {"op": "schedule_post", "channel": "general", "content": "x", "at": "in 5m"}
    )
    a["_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()  # approved too late
    out = await cog.apply(cb.Pending(MANAGED, [a], generation=cog.generation))
    assert "FAILED" in out[0] and "passed" in out[0]
    assert await rows(db, ScheduledPost) == []


# ---------------------------------------------------------------- events


def wire_events(g):
    made = {}

    async def create_scheduled_event(**kw):
        ev = SimpleNamespace(id=555, deleted=False, **kw)

        async def delete(**_):
            ev.deleted = True

        ev.delete = delete
        made["event"] = ev
        return ev

    g.create_scheduled_event = create_scheduled_event
    g.get_scheduled_event = lambda eid: made.get("event") if eid == 555 else None
    return made


async def test_voice_event_preview_apply_undo(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    lounge = t.FakeChannel("lounge", 60)
    lounge.type = SimpleNamespace(name="voice")
    g.channels.append(lounge)
    made = wire_events(g)
    a = await cog.pin(
        g,
        {
            "op": "create_event",
            "name": "Study session",
            "start": "in 1d",
            "channel": "lounge",
            "description": "Bring notes",
        },
    )
    assert "members can see" in cog.describe(a)
    out = await cog.apply(cb.Pending(MANAGED, [a], generation=cog.generation))
    assert out[0].startswith("1. ok")
    ev = made["event"]
    assert ev.channel is lounge and ev.entity_type == cb.discord.EntityType.voice
    assert ev.privacy_level == cb.discord.PrivacyLevel.guild_only
    _, out = await tu.undo(cog)
    assert out[0].startswith("1. ok") and ev.deleted


async def test_external_event_needs_location_and_end(tmp_path):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    made = wire_events(g)
    out = await t.run(cog, [{"op": "create_event", "name": "Meetup", "start": "in 1d"}])
    assert "FAILED" in out[0] and "location" in out[0]
    out = await t.run(
        cog, [{"op": "create_event", "name": "Meetup", "start": "in 1d", "location": "Library"}]
    )
    assert "FAILED" in out[0] and "end time" in out[0]
    out = await t.run(
        cog,
        [
            {
                "op": "create_event",
                "name": "Meetup",
                "start": "in 2d",
                "end": "in 1d",
                "location": "Library",
            }
        ],
    )
    assert "FAILED" in out[0] and "before it starts" in out[0]
    out = await t.run(
        cog,
        [
            {
                "op": "create_event",
                "name": "Meetup",
                "start": "in 1d",
                "end": "in 2d",
                "location": "Library",
            }
        ],
    )
    assert out[0].startswith("1. ok") and made["event"].location == "Library"


async def test_event_in_a_text_channel_is_refused(tmp_path):
    cog = t.make_cog(tmp_path)
    t.FakeChannel.type = SimpleNamespace(name="text")
    try:
        out = await t.run(
            cog, [{"op": "create_event", "name": "X", "start": "in 1d", "channel": "general"}]
        )
    finally:
        del t.FakeChannel.type
    assert "FAILED" in out[0] and "voice or stage" in out[0]


# ---------------------------------------------------------------- reminders


async def test_remind_me_is_for_the_owner_and_undoable(tmp_path, db):
    cog = t.make_cog(tmp_path)
    g = cog.bot.guilds[0]
    a = await cog.pin(g, {"op": "remind_me", "text": "Call the venue", "at": "in 3h"})
    assert "DMs you at" in cog.describe(a)
    out = await cog.apply(cb.Pending(MANAGED, [a], generation=cog.generation))
    assert out[0].startswith("1. ok")
    (r,) = await rows(db, Reminder)
    assert r.user_discord_id == OWNER and r.message == "Call the venue"
    _, out = await tu.undo(cog)
    assert out[0].startswith("1. ok") and await rows(db, Reminder) == []


def test_new_ops_cannot_name_extra_keys():
    a = {"op": "remind_me", "text": "x", "at": "in 1h", "user": "someone-else"}
    assert "doesn't take user" in cb.plan_problem([a])


@pytest.mark.parametrize("op", ["cancel_scheduled_post", "delete_event", "cancel_reminder"])
def test_new_undo_ops_are_not_for_claude(op):
    assert "never does" in cb.plan_problem([{"op": op}])
