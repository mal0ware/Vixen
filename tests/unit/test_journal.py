"""Architect phase 1 (read-only): server snapshots, their diff, and the journal store.

The store runs on in-memory SQLite, so no Postgres is needed.
"""

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import discord
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from vixen.models import Base
from vixen.services import journal_store as js
from vixen.services import server_snapshot as ss

pytest.importorskip("aiosqlite")

G = 900
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------- fakes


class FakeRole:
    """Hashable, like discord.Role (overwrites are keyed by role)."""

    def __init__(self, rid, name, pos, **perms):
        self.id, self.name, self.position = rid, name, pos
        self.color = discord.Colour.default()
        self.hoist = self.mentionable = self.managed = False
        self.permissions = discord.Permissions(**perms)


role = FakeRole


def channel(cid, name, kind="text", category=None, topic=None, overwrites=None, pos=0):
    return SimpleNamespace(
        id=cid,
        name=name,
        type=SimpleNamespace(name=kind),
        category=category,
        topic=topic,
        overwrites=overwrites or {},
        position=pos,
    )


def guild():
    everyone = role(1, "@everyone", 0, view_channel=True)
    member = role(2, "Member", 1, send_messages=True)
    cat = channel(10, "Community", kind="category")
    general = channel(11, "general", category=cat, topic="say hi", pos=1)
    staff = channel(
        12,
        "staff",
        category=cat,
        overwrites={everyone: discord.PermissionOverwrite(view_channel=False)},
        pos=2,
    )
    return SimpleNamespace(
        id=G,
        name="Mal's server",
        member_count=3,
        roles=[everyone, member],
        channels=[cat, general, staff],
    )


# ---------------------------------------------------------------- snapshot and diff


def test_take_records_roles_channels_and_overwrites():
    snap = ss.take(guild())
    assert snap["roles"]["2"]["perms"] == ["send_messages"]
    assert snap["channels"]["11"]["category"] == "10"
    assert snap["channels"]["12"]["overwrites"]["role:1"] == {
        "allow": [],
        "deny": ["read_messages"],
    }


def test_no_changes_means_empty_diff():
    a = ss.take(guild())
    assert ss.diff(a, copy.deepcopy(a)) == []


def test_diff_names_renames_not_add_remove():
    a = ss.take(guild())
    b = copy.deepcopy(a)
    b["roles"]["2"]["name"] = "Members"
    b["channels"]["11"]["name"] = "lobby"
    out = ss.diff(a, b)
    assert "Role renamed: @Member -> @Members" in out
    assert "Channel renamed: #general -> #lobby" in out
    assert not any("added" in x or "removed" in x for x in out)


def test_diff_permissions_topics_moves_and_overwrites():
    a = ss.take(guild())
    b = copy.deepcopy(a)
    b["roles"]["2"]["perms"] = ["attach_files"]
    b["channels"]["11"]["topic"] = "new"
    b["channels"]["11"]["category"] = None
    b["channels"]["12"]["overwrites"]["role:2"] = {"allow": ["read_messages"], "deny": []}
    b["channels"]["12"]["overwrites"]["role:1"] = {
        "allow": [],
        "deny": ["read_messages", "send_messages"],
    }
    out = ss.diff(a, b)
    assert "Role @Member permissions: +attach_files; -send_messages" in out
    assert "Channel #general topic changed" in out
    assert "Channel #general moved: Community -> no category" in out
    assert "Channel #staff: overwrite added for @Member" in out
    assert "Channel #staff: @@everyone deny +send_messages" in out


def test_diff_added_and_removed():
    a = ss.take(guild())
    b = copy.deepcopy(a)
    del b["channels"]["12"]
    b["channels"]["13"] = dict(a["channels"]["11"], name="news")
    b["roles"]["3"] = dict(a["roles"]["2"], name="Helper")
    del b["roles"]["2"]
    out = ss.diff(a, b)
    assert "Channel removed: #staff" in out
    assert "Channel added: #news (text) in Community" in out
    assert "Role added: @Helper" in out and "Role removed: @Member" in out


def test_week_report_reads_well():
    a = ss.take(guild())
    b = copy.deepcopy(a)
    b["channels"]["11"]["name"] = "lobby"
    events = [
        ("member_join", "sam"),
        ("member_join", "kit"),
        ("member_leave", "old"),
        ("message_delete", "in <#11>"),
    ]
    text = ss.week_report(a, b, events, {11: 40, 12: 2})
    assert "Layout: 1 change(s)." in text and "Channel renamed: #general -> #lobby" in text
    assert "Members: 2 joined, 1 left." in text
    assert "Messages: 42." in text and "#lobby: 40" in text
    assert "message_delete" in text


def test_week_report_without_history():
    text = ss.week_report(None, ss.take(guild()), [], {})
    assert "no earlier snapshot" in text and "Messages: 0." in text


# ---------------------------------------------------------------- store


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


async def msg(s, mid, ch=11, at=T0, bot=False, text="hi"):
    await js.record_message(
        s,
        message_id=mid,
        guild_id=G,
        channel_id=ch,
        author_id=5,
        author_bot=bot,
        created_at=at,
        content=text,
    )


async def test_messages_are_recorded_once_and_counted(session):
    await msg(session, 1)
    await msg(session, 1)  # duplicate gateway delivery
    await msg(session, 2, ch=12)
    await msg(session, 3, bot=True)
    await msg(session, 4, at=T0 - timedelta(days=30))
    counts = await js.message_counts_since(session, G, T0 - timedelta(days=7))
    assert counts == {11: 1, 12: 1}
    with_bots = await js.message_counts_since(session, G, T0 - timedelta(days=7), include_bots=True)
    assert with_bots == {11: 2, 12: 1}


async def test_edit_returns_the_old_text_and_delete_marks(session):
    await msg(session, 1, text="before")
    assert await js.record_edit(session, 1, "after", now=T0) == "before"
    assert await js.record_edit(session, 99, "x") is None
    rows = await js.record_delete(session, [1, 99])
    assert [r.message_id for r in rows] == [1] and rows[0].deleted
    assert await js.record_delete(session, []) == []


async def test_old_text_is_forgotten_but_counts_stay(session):
    await msg(session, 1, at=T0 - timedelta(days=40), text="old")
    await msg(session, 2, at=T0 - timedelta(days=1), text="new")
    assert await js.forget_old_text(session, 30, now=T0) == 1
    assert await js.forget_old_text(session, 30, now=T0) == 0
    counts = await js.message_counts_since(session, G, T0 - timedelta(days=60))
    assert counts == {11: 2}


async def test_events_in_order_and_summaries_flattened(session):
    await js.add_event(session, G, "member_join", "sam", 5, now=T0)
    await js.add_event(session, G, "role_update", "@Mem\nber " + "x" * 600, now=T0 + timedelta(1))
    await js.add_event(session, G, "member_join", "early", now=T0 - timedelta(days=9))
    ev = await js.events_since(session, G, T0 - timedelta(days=7))
    assert [k for k, _ in ev] == ["member_join", "role_update"]
    assert "\n" not in ev[1][1] and len(ev[1][1]) == js.SUMMARY_MAX


async def test_snapshot_only_stored_when_layout_changes(session):
    snap = ss.take(guild())
    assert await js.save_snapshot(session, snap, now=T0)
    same = dict(snap, member_count=99)  # member count alone isn't a layout change
    assert not await js.save_snapshot(session, same, now=T0 + timedelta(hours=1))
    changed = copy.deepcopy(snap)
    changed["roles"]["2"]["name"] = "Members"
    assert await js.save_snapshot(session, changed, now=T0 + timedelta(days=2))
    _, old = await js.latest_snapshot(session, G, at_or_before=T0 + timedelta(days=1))
    assert old["roles"]["2"]["name"] == "Member"
    _, new = await js.latest_snapshot(session, G)
    assert new["roles"]["2"]["name"] == "Members"
    assert await js.latest_snapshot(session, 12345) is None


async def test_prune_deletes_old_rows_but_keeps_a_baseline(session):
    await msg(session, 1, at=T0 - timedelta(days=120))
    await msg(session, 2, at=T0 - timedelta(days=10))
    await js.add_event(session, G, "member_join", "old", now=T0 - timedelta(days=100))
    await js.add_event(session, G, "member_join", "new", now=T0)
    snap = ss.take(guild())
    for i, days in enumerate((200, 150, 5)):
        changed = copy.deepcopy(snap)
        changed["roles"]["2"]["name"] = f"v{i}"
        await js.save_snapshot(session, changed, now=T0 - timedelta(days=days))
    out = await js.prune(session, 90, now=T0)
    assert out == {"messages": 1, "events": 1, "snapshots": 1}
    _, base = await js.latest_snapshot(session, G, at_or_before=T0 - timedelta(days=90))
    assert base["roles"]["2"]["name"] == "v1"  # the newest old one stays as the baseline


async def test_first_week_baseline_is_the_oldest_snapshot(session):
    snap = ss.take(guild())
    await js.save_snapshot(session, snap, now=T0 - timedelta(days=3))
    changed = copy.deepcopy(snap)
    changed["roles"]["2"]["name"] = "Members"
    await js.save_snapshot(session, changed, now=T0 - timedelta(days=1))
    since = T0 - timedelta(days=7)
    assert await js.latest_snapshot(session, G, at_or_before=since) is None
    _, first = await js.oldest_snapshot_since(session, G, since)
    assert first["roles"]["2"]["name"] == "Member"
