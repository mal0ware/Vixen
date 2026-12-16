"""Lottery service.

Lifecycle of a draw

    /lottery enter N   user spends N lottery_tickets, adds N entries
    /lottery pool      anyone can read total entries + pot value
    /lottery draw      admin picks a weighted random winner; pot pays out;
                       all entries cleared

The pot is computed as `total_entries * ticket_price`. The catalog price
of `lottery_ticket` is the source of truth; if you change it, future
draws will be larger or smaller. Past draws aren't retconned (we read the
price at draw time).

Atomicity

`enter` and `draw` are both single-transaction operations from the cog's
perspective. `enter` decrements inventory and writes the LotteryEntry row
in one session — if the row write fails, the ticket isn't burned. `draw`
selects the winner, credits the pot, and truncates the table — if the
credit fails, no entries are cleared, so we don't lose state.
"""

from __future__ import annotations

import random
from typing import cast

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import LotteryEntry
from .economy import MAX_CASH, EconomyError, change_cash, lock_user
from .items import ITEMS
from .shop import remove_item

# --------------------------------------------------------------------------- #
# Domain errors
# --------------------------------------------------------------------------- #


class NoEntriesError(EconomyError):
    """/lottery draw called with zero entries — nothing to draw against."""


# Postgres advisory-lock key for lottery state ("VIXL").
_LOTTERY_LOCK_KEY = 0x5649584C


async def _lottery_lock(session: AsyncSession) -> None:
    """Serialize every /lottery enter and /lottery draw.

    enter locks user, then item, then entry rows; draw locks the entry rows,
    then the winner's user row. Those orders conflict, so a draw and an
    enter could deadlock. Taking this transaction-scoped lock first in both
    means they never overlap. SQLite (unit tests) has no advisory locks and
    no concurrency to guard against, so it is skipped there.
    """
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOTTERY_LOCK_KEY})


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


async def enter(
    session: AsyncSession,
    user_id: int,
    count: int,
) -> int:
    """Stake `count` lottery_tickets into the current draw.

    Returns the user's NEW total ticket count for this lottery (not their
    inventory).

    Raises:
        InvalidAmountError: count <= 0.
        InsufficientItemsError: user owns fewer than `count` lottery_tickets.
    """
    if count <= 0:
        from .economy import InvalidAmountError

        raise InvalidAmountError(f"count must be positive, got {count}")

    await _lottery_lock(session)

    # Burn the tickets from inventory first. If they don't have them,
    # InsufficientItemsError propagates and we never touch lottery state.
    await remove_item(session, user_id, "lottery_ticket", qty=count)

    # UPSERT the LotteryEntry row — the model's PK is user_discord_id, so
    # at most one row exists per user per draw.
    # Locked and re-read: a /lottery draw running now holds this row, and
    # without the lock the update hit a row the draw had just deleted
    # (StaleDataError). After the draw commits, get() finds nothing and we
    # start a fresh entry for the next draw.
    existing = await session.get(
        LotteryEntry, user_id, with_for_update=True, populate_existing=True
    )
    if existing is None:
        existing = LotteryEntry(user_discord_id=user_id, tickets=count)
        session.add(existing)
    else:
        existing.tickets += count

    await session.flush()
    return existing.tickets


async def pool(session: AsyncSession) -> tuple[int, int]:
    """Return (total_entries, pot_in_cash) for the current draw.

    Pot = total_entries * lottery_ticket.price.
    """
    total = await session.scalar(select(func.coalesce(func.sum(LotteryEntry.tickets), 0)))
    total_entries = int(total or 0)
    pot = total_entries * ITEMS["lottery_ticket"].price
    return total_entries, pot


async def draw(
    session: AsyncSession,
    *,
    rng: random.Random | None = None,
) -> tuple[int, int, int]:
    """Pick a winner weighted by entries, credit them the pot, clear entries.

    Returns (winner_id, paid, total_entries_in_draw). `paid` is the pot,
    or less if the full pot would push the winner past MAX_CASH: the
    winner is paid up to the cap and the rest is forfeited. (Raising
    instead blocked every draw once the pot passed the cap, and re-rolled
    the winner whenever a near-cap player won.)

    Raises:
        NoEntriesError: nobody has staked anything yet.
    """
    rng = cast(random.Random, rng or random)  # the module duck-types Random

    await _lottery_lock(session)

    # FOR UPDATE: a second /lottery draw running at the same time waits
    # here, then finds the rows gone and raises NoEntriesError instead of
    # paying the same pot twice.
    rows = (
        await session.execute(
            select(LotteryEntry.user_discord_id, LotteryEntry.tickets).with_for_update()
        )
    ).all()
    if not rows:
        raise NoEntriesError("nobody is in the current draw")

    user_ids = [r[0] for r in rows]
    weights = [r[1] for r in rows]
    total_entries = sum(weights)
    pot = total_entries * ITEMS["lottery_ticket"].price

    winner_id: int = rng.choices(user_ids, weights=weights, k=1)[0]

    # Credit the winner first. If this raises, we abort before clearing
    # entries — losing the pot would be worse than re-running /draw.
    winner = await lock_user(session, winner_id)
    paid = min(pot, MAX_CASH - winner.cash)
    if paid > 0:
        await change_cash(session, winner_id, paid, reason="lottery_win")

    # Clear the entries this draw counted. Only those: an entry inserted
    # by /lottery enter after the SELECT above wasn't in the draw, so it
    # carries over to the next one instead of being burned.
    await session.execute(delete(LotteryEntry).where(LotteryEntry.user_discord_id.in_(user_ids)))
    await session.flush()

    return winner_id, paid, total_entries
