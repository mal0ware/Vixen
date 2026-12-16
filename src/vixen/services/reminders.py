"""Reminders service.

Public API:

    parse_duration(s)            "5m", "1h30m", "2d" -> seconds. Raises ValueError.
    create(session, ...)         insert a Reminder row, return it
    list_for_user(session, uid)  open reminders for one user
    cancel(session, id, uid)     delete one (must own it)
    due(session, now)            unfired reminders with due_at <= now
    mark_fired(session, id)      flip the `fired` flag

The cog wires `due` into a `discord.ext.tasks.loop` polling every ~30 s,
DMs the user, then calls `mark_fired`. Polling at this rate means the
worst-case lag is half the loop interval (~15 s) — fine for a reminder.
A future enhancement could swap to a sleep-until-next-due pattern if the
table grows large.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Reminder
from .economy import get_or_create_user

# --------------------------------------------------------------------------- #
# Duration parsing
# --------------------------------------------------------------------------- #

# Matches one or more "<number><unit>" pairs separated by optional whitespace.
# Units: s (seconds), m (minutes), h (hours), d (days). Case-insensitive.
_DURATION_TOKEN = re.compile(r"(\d+)\s*([smhd])", re.IGNORECASE)
# The whole input must be tokens: "1h30" or "5m please" used to parse as
# just "1h" / "5m" and silently drop the rest.
_DURATION_FULL = re.compile(r"(?:\s*\d+\s*[smhd])+\s*", re.IGNORECASE)
_DURATION_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# Longest reminder we accept. Without a cap, "99999999999d" overflowed
# timedelta and the command died without answering.
MAX_DURATION_SECONDS = 365 * 86400

# Mirrors Reminder.message (String(500)); longer text failed in Postgres.
MAX_MESSAGE_LENGTH = 500


def parse_duration(s: str) -> int:
    """Parse a human-readable duration like "5m", "1h30m", "2d" -> total seconds.

    Multiple components compose: "1d2h30m" = 1 day + 2 hours + 30 minutes.
    Whitespace between components is allowed and ignored.

    Raises:
        ValueError: not made only of tokens, the result is <= 0, or it is
            longer than MAX_DURATION_SECONDS (365 days).
    """
    if len(s) > 100 or not _DURATION_FULL.fullmatch(s):
        raise ValueError(f"can't parse duration: {s!r} (try '5m' or '1h30m')")
    matches = _DURATION_TOKEN.findall(s)
    total = sum(int(n) * _DURATION_UNIT_SECONDS[u.lower()] for n, u in matches)
    if total <= 0:
        raise ValueError(f"duration must be positive: {s!r}")
    if total > MAX_DURATION_SECONDS:
        raise ValueError("duration can be at most 365 days")
    return total


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


async def create(
    session: AsyncSession,
    user_id: int,
    message: str,
    seconds_from_now: int,
    *,
    now: datetime | None = None,
) -> Reminder:
    """Insert a new reminder due `seconds_from_now` from now (or `now` arg).

    The `now` parameter is a test seam — pass an explicit datetime so the
    test is deterministic. Production passes nothing and we use UTC now.

    Raises:
        ValueError: message is blank or longer than MAX_MESSAGE_LENGTH.
    """
    if not message.strip():
        raise ValueError("reminder text can't be empty")
    if len(message) > MAX_MESSAGE_LENGTH:
        raise ValueError(f"reminder text can be at most {MAX_MESSAGE_LENGTH} characters")

    # Reminder.user_discord_id is FK -> users; ensure the row exists so a
    # user who has never had a cash event can still set a reminder.
    await get_or_create_user(session, user_id)

    base = now or datetime.now(UTC)
    due_at = base + timedelta(seconds=seconds_from_now)
    reminder = Reminder(
        user_discord_id=user_id,
        message=message,
        due_at=due_at,
        fired=False,
    )
    session.add(reminder)
    await session.flush()
    return reminder


async def list_for_user(session: AsyncSession, user_id: int) -> list[Reminder]:
    """Return the user's unfired reminders, soonest first."""
    rows = (
        (
            await session.execute(
                select(Reminder)
                .where(
                    Reminder.user_discord_id == user_id,
                    Reminder.fired.is_(False),
                )
                .order_by(Reminder.due_at)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def cancel(session: AsyncSession, reminder_id: int, user_id: int) -> bool:
    """Delete a reminder. Returns True if a row was actually removed.

    Scopes by both id AND user_id so users can't cancel each other's
    reminders by guessing IDs.
    """
    result = await session.execute(
        delete(Reminder).where(
            Reminder.id == reminder_id,
            Reminder.user_discord_id == user_id,
        )
    )
    # DELETE yields a CursorResult at runtime; execute() is typed as plain Result.
    return (cast(CursorResult[Any], result).rowcount or 0) > 0


async def due(session: AsyncSession, now: datetime | None = None) -> list[Reminder]:
    """Return all unfired reminders whose due_at has passed.

    Uses the composite index (due_at, fired) so this scales fine as the
    table grows.
    """
    when = now or datetime.now(UTC)
    rows = (
        (
            await session.execute(
                select(Reminder)
                .where(
                    Reminder.fired.is_(False),
                    Reminder.due_at <= when,
                )
                .order_by(Reminder.due_at)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def mark_fired(session: AsyncSession, reminder_id: int) -> None:
    """Set fired=True on a reminder. Idempotent — a no-op if already fired."""
    reminder = await session.get(Reminder, reminder_id)
    if reminder is not None:
        reminder.fired = True
        await session.flush()
