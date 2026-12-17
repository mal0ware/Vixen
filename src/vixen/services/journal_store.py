"""Database access for the journal (Architect phase 1, read-only).

Plain SQLAlchemy that works on Postgres (production) and SQLite (the unit tests).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vixen.models.journal import JournalEvent, JournalMessage, ServerSnapshot
from vixen.services.server_snapshot import Snapshot

SUMMARY_MAX = 500


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


async def record_message(
    s: AsyncSession,
    *,
    message_id: int,
    guild_id: int,
    channel_id: int,
    author_id: int,
    author_bot: bool,
    created_at: datetime,
    content: str | None,
) -> None:
    """Store a message once; a second call for the same ID does nothing."""
    if await s.get(JournalMessage, message_id) is not None:
        return
    s.add(
        JournalMessage(
            message_id=message_id,
            guild_id=guild_id,
            channel_id=channel_id,
            author_id=author_id,
            author_bot=author_bot,
            created_at=created_at,
            content=content,
        )
    )
    await s.flush()


async def record_edit(
    s: AsyncSession, message_id: int, content: str, now: datetime | None = None
) -> str | None:
    """Update a message's text. Returns the text before the edit, if it was kept."""
    row = await s.get(JournalMessage, message_id)
    if row is None:
        return None
    before = row.content
    row.edited_at = _now(now)
    # Never bring text back: not for a deleted message, nor one whose text was
    # dropped (too old, or text isn't kept at all).
    if row.content is not None and not row.deleted:
        row.content = content
    await s.flush()
    return before


async def record_delete(s: AsyncSession, message_ids: list[int]) -> list[JournalMessage]:
    """Mark messages deleted and drop their text at once. Returns the rows that were known."""
    if not message_ids:
        return []
    rows = list(
        (await s.execute(select(JournalMessage).where(JournalMessage.message_id.in_(message_ids))))
        .scalars()
        .all()
    )
    for r in rows:
        r.deleted = True
        r.content = None  # a member deleted it: don't keep what they took back
    await s.flush()
    return rows


async def add_event(
    s: AsyncSession,
    guild_id: int,
    kind: str,
    summary: str,
    subject_id: int | None = None,
    now: datetime | None = None,
) -> None:
    s.add(
        JournalEvent(
            guild_id=guild_id,
            at=_now(now),
            kind=kind[:40],
            subject_id=subject_id,
            summary=" ".join(summary.split())[:SUMMARY_MAX],
        )
    )
    await s.flush()


async def latest_snapshot(
    s: AsyncSession, guild_id: int, at_or_before: datetime | None = None
) -> tuple[datetime, Snapshot] | None:
    q = select(ServerSnapshot).where(ServerSnapshot.guild_id == guild_id)
    if at_or_before is not None:
        q = q.where(ServerSnapshot.taken_at <= at_or_before)
    row = (await s.execute(q.order_by(ServerSnapshot.taken_at.desc()).limit(1))).scalars().first()
    return (row.taken_at, json.loads(row.data)) if row else None


async def oldest_snapshot_since(
    s: AsyncSession, guild_id: int, since: datetime
) -> tuple[datetime, Snapshot] | None:
    """The first snapshot taken at or after `since` (the baseline when none is older)."""
    row = (
        (
            await s.execute(
                select(ServerSnapshot)
                .where(ServerSnapshot.guild_id == guild_id, ServerSnapshot.taken_at >= since)
                .order_by(ServerSnapshot.taken_at.asc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    return (row.taken_at, json.loads(row.data)) if row else None


async def save_snapshot(s: AsyncSession, snap: Snapshot, now: datetime | None = None) -> bool:
    """Store a snapshot unless the layout is the same as the latest one. True if stored."""
    guild_id = int(snap["guild_id"])
    last = await latest_snapshot(s, guild_id)
    body = {k: v for k, v in snap.items() if k != "member_count"}
    if last is not None:
        prev = {k: v for k, v in last[1].items() if k != "member_count"}
        if prev == body:
            return False
    s.add(ServerSnapshot(guild_id=guild_id, taken_at=_now(now), data=json.dumps(snap)))
    await s.flush()
    return True


async def events_since(s: AsyncSession, guild_id: int, since: datetime) -> list[tuple[str, str]]:
    rows = (
        await s.execute(
            select(JournalEvent.kind, JournalEvent.summary)
            .where(JournalEvent.guild_id == guild_id, JournalEvent.at >= since)
            .order_by(JournalEvent.at, JournalEvent.id)
        )
    ).all()
    return [(k, v) for k, v in rows]


async def message_counts_since(
    s: AsyncSession, guild_id: int, since: datetime, include_bots: bool = False
) -> dict[int, int]:
    q = select(JournalMessage.channel_id, func.count()).where(
        JournalMessage.guild_id == guild_id, JournalMessage.created_at >= since
    )
    if not include_bots:
        q = q.where(JournalMessage.author_bot.is_(False))
    rows = (await s.execute(q.group_by(JournalMessage.channel_id))).all()
    return {int(c): int(n) for c, n in rows}


async def forget_old_text(s: AsyncSession, keep_days: int, now: datetime | None = None) -> int:
    """Drop message text older than `keep_days` (the row and its counts stay)."""
    cutoff = _now(now) - timedelta(days=keep_days)
    res = await s.execute(
        update(JournalMessage)
        .where(JournalMessage.created_at < cutoff, JournalMessage.content.is_not(None))
        .values(content=None)
    )
    await s.flush()
    return int(getattr(res, "rowcount", 0) or 0)


async def prune(s: AsyncSession, retain_days: int, now: datetime | None = None) -> dict[str, int]:
    """Delete message rows and events older than `retain_days`, and old snapshots.

    Per server, the newest snapshot older than the cutoff is kept as a baseline.
    """
    cutoff = _now(now) - timedelta(days=retain_days)
    m = await s.execute(delete(JournalMessage).where(JournalMessage.created_at < cutoff))
    e = await s.execute(delete(JournalEvent).where(JournalEvent.at < cutoff))
    keep = (
        select(func.max(ServerSnapshot.id))
        .where(ServerSnapshot.taken_at < cutoff)
        .group_by(ServerSnapshot.guild_id)
    )
    keep_ids = [i for (i,) in (await s.execute(keep)).all()]
    q = delete(ServerSnapshot).where(ServerSnapshot.taken_at < cutoff)
    if keep_ids:
        q = q.where(ServerSnapshot.id.not_in(keep_ids))
    snaps = await s.execute(q)
    await s.flush()
    return {
        "messages": int(getattr(m, "rowcount", 0) or 0),
        "events": int(getattr(e, "rowcount", 0) or 0),
        "snapshots": int(getattr(snaps, "rowcount", 0) or 0),
    }
