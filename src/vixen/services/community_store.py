"""Database access for the community features.

Plain SQLAlchemy that works on Postgres (production) and SQLite (the unit tests),
so no dialect-specific upserts: rows are read, then created or updated.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vixen.models.community import (
    GuildConfig,
    LevelReward,
    MemberXP,
    ModCase,
    ScheduledPost,
    Ticket,
)
from vixen.services import leveling
from vixen.services.scheduling import decide

CONFIG_FIELDS = {
    c.name
    for c in GuildConfig.__table__.columns
    if c.name not in ("guild_id", "created_at", "updated_at")
}


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def as_utc(dt: datetime) -> datetime:
    """SQLite drops the time zone; treat naive values from the database as UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite drops the time zone; treat naive values from the database as UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


# ------------------------------------------------------------------ config


async def get_config(session: AsyncSession, guild_id: int) -> GuildConfig:
    """The server's settings row, created with everything off if missing."""
    cfg = await session.get(GuildConfig, guild_id)
    if cfg is None:
        cfg = GuildConfig(
            guild_id=guild_id,
            automod_enabled=False,
            block_links=False,
            levels_enabled=False,
            stack_rewards=True,
        )
        session.add(cfg)
        await session.flush()
    return cfg


async def set_config(session: AsyncSession, guild_id: int, **values) -> GuildConfig:
    unknown = set(values) - CONFIG_FIELDS
    if unknown:
        raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    cfg = await get_config(session, guild_id)
    for k, v in values.items():
        setattr(cfg, k, v)
    await session.flush()
    return cfg


# ------------------------------------------------------------------ cases


async def add_case(
    session: AsyncSession,
    guild_id: int,
    action: str,
    target_id: int,
    moderator_id: int,
    reason: str | None,
) -> ModCase:
    last = await session.scalar(
        select(func.max(ModCase.case_no)).where(ModCase.guild_id == guild_id)
    )
    case = ModCase(
        guild_id=guild_id,
        case_no=(last or 0) + 1,
        action=action,
        target_id=target_id,
        moderator_id=moderator_id,
        reason=(reason or None) and reason[:1000],
    )
    session.add(case)
    await session.flush()
    return case


async def cases_for(
    session: AsyncSession, guild_id: int, target_id: int, limit: int = 15
) -> list[ModCase]:
    rows = await session.scalars(
        select(ModCase)
        .where(ModCase.guild_id == guild_id, ModCase.target_id == target_id)
        .order_by(ModCase.case_no.desc())
        .limit(limit)
    )
    return list(rows)


async def count_recent(
    session: AsyncSession, guild_id: int, target_id: int, action: str, since: datetime
) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(ModCase)
            .where(
                ModCase.guild_id == guild_id,
                ModCase.target_id == target_id,
                ModCase.action == action,
                ModCase.created_at >= since,
            )
        )
        or 0
    )


# ------------------------------------------------------------------ levels


async def add_message_xp(
    session: AsyncSession, guild_id: int, user_id: int, now: datetime | None = None, rng=None
) -> tuple[MemberXP, int, int]:
    """Count a message. Returns (row, xp gained, previous level)."""
    now = _now(now)
    row = await session.get(MemberXP, (guild_id, user_id))
    if row is None:
        row = MemberXP(guild_id=guild_id, user_id=user_id, xp=0, level=0, messages=0)
        session.add(row)
    last = _aware(row.last_award_at)
    gained = leveling.award(last.timestamp() if last else None, now.timestamp(), rng)
    before = row.level
    row.messages = (row.messages or 0) + 1
    if gained:
        row.xp = (row.xp or 0) + gained
        row.level = leveling.level_for_xp(row.xp)
        row.last_award_at = now
    await session.flush()
    return row, gained, before


async def get_xp(session: AsyncSession, guild_id: int, user_id: int) -> MemberXP | None:
    return await session.get(MemberXP, (guild_id, user_id))


async def rank_of(session: AsyncSession, guild_id: int, xp: int) -> int:
    higher = await session.scalar(
        select(func.count())
        .select_from(MemberXP)
        .where(MemberXP.guild_id == guild_id, MemberXP.xp > xp)
    )
    return (higher or 0) + 1


async def top_xp(session: AsyncSession, guild_id: int, limit: int = 10) -> list[MemberXP]:
    rows = await session.scalars(
        select(MemberXP)
        .where(MemberXP.guild_id == guild_id)
        .order_by(MemberXP.xp.desc(), MemberXP.user_id)
        .limit(limit)
    )
    return list(rows)


async def rewards(session: AsyncSession, guild_id: int) -> dict[int, int]:
    rows = await session.scalars(select(LevelReward).where(LevelReward.guild_id == guild_id))
    return {r.level: r.role_id for r in rows}


async def set_reward(session: AsyncSession, guild_id: int, level: int, role_id: int | None) -> None:
    if not 1 <= level <= leveling.MAX_LEVEL:
        raise ValueError(f"level must be between 1 and {leveling.MAX_LEVEL}")
    row = await session.get(LevelReward, (guild_id, level))
    if role_id is None:
        if row is not None:
            await session.delete(row)
    elif row is None:
        session.add(LevelReward(guild_id=guild_id, level=level, role_id=role_id))
    else:
        row.role_id = role_id
    await session.flush()


# ------------------------------------------------------------------ tickets


async def open_ticket(
    session: AsyncSession, guild_id: int, opener_id: int, subject: str | None
) -> Ticket:
    last = await session.scalar(select(func.max(Ticket.number)).where(Ticket.guild_id == guild_id))
    t = Ticket(
        guild_id=guild_id,
        number=(last or 0) + 1,
        opener_id=opener_id,
        subject=(subject or None) and subject[:200],
        open=True,
    )
    session.add(t)
    await session.flush()
    return t


async def open_tickets_for(session: AsyncSession, guild_id: int, opener_id: int) -> list[Ticket]:
    rows = await session.scalars(
        select(Ticket).where(
            Ticket.guild_id == guild_id, Ticket.opener_id == opener_id, Ticket.open.is_(True)
        )
    )
    return list(rows)


async def count_open_tickets(session: AsyncSession, guild_id: int) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(Ticket)
            .where(Ticket.guild_id == guild_id, Ticket.open.is_(True))
        )
        or 0
    )


async def ticket_by_thread(session: AsyncSession, thread_id: int) -> Ticket | None:
    return await session.scalar(select(Ticket).where(Ticket.thread_id == thread_id))


async def close_ticket(
    session: AsyncSession, ticket: Ticket, closed_by: int, now: datetime | None = None
) -> None:
    ticket.open = False
    ticket.closed_by = closed_by
    ticket.closed_at = _now(now)
    await session.flush()


# ------------------------------------------------------------------ scheduled posts


async def schedule_post(
    session: AsyncSession,
    guild_id: int,
    channel_id: int,
    created_by: int,
    due_at: datetime,
    *,
    content: str | None = None,
    design: str | None = None,
    repeat: timedelta | None = None,
) -> ScheduledPost:
    if bool(content) == bool(design):
        raise ValueError("give either text or a design, not both")
    post = ScheduledPost(
        guild_id=guild_id,
        channel_id=channel_id,
        created_by=created_by,
        content=content,
        design=design,
        due_at=due_at,
        repeat_minutes=int(repeat.total_seconds() // 60) if repeat else None,
        enabled=True,
        skipped_runs=0,
    )
    session.add(post)
    await session.flush()
    return post


async def due_posts(
    session: AsyncSession, now: datetime | None = None
) -> list[tuple[ScheduledPost, bool, bool]]:
    """Posts whose time has come, as (post, run_now, late).

    Applies the catch-up policy from `scheduling.decide` and moves each post on:
    one-offs are disabled, repeating posts get their next future slot. The caller
    sends the ones with run_now and commits.
    """
    now = _now(now)
    rows = list(
        await session.scalars(
            select(ScheduledPost)
            .where(ScheduledPost.enabled.is_(True), ScheduledPost.due_at <= now)
            # Two Vixen processes (say, during a restart) never take the same post.
            .with_for_update(skip_locked=True)
        )
    )
    out = []
    for post in rows:
        repeat = timedelta(minutes=post.repeat_minutes) if post.repeat_minutes else None
        d = decide(as_utc(post.due_at), now, repeat)
        post.skipped_runs = (post.skipped_runs or 0) + d.skipped_runs
        if d.next_due is None:
            post.enabled = False
        else:
            post.due_at = d.next_due
        if d.run_now:
            post.last_run_at = now
        out.append((post, d.run_now, d.late))
    await session.flush()
    return out


async def posts_for_guild(session: AsyncSession, guild_id: int) -> list[ScheduledPost]:
    rows = await session.scalars(
        select(ScheduledPost)
        .where(ScheduledPost.guild_id == guild_id, ScheduledPost.enabled.is_(True))
        .order_by(ScheduledPost.due_at)
    )
    return list(rows)


async def cancel_post(session: AsyncSession, guild_id: int, post_id: int) -> bool:
    post = await session.get(ScheduledPost, post_id)
    if post is None or post.guild_id != guild_id or not post.enabled:
        return False
    post.enabled = False
    await session.flush()
    return True
