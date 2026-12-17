"""Economy service.

Cogs call these functions to manipulate the persistent economy state.

Design rules:

1. **Sessions come from the caller.** Each function takes an `AsyncSession`
   so the cog can decide the transaction boundary. This makes it possible
   to compose multiple service calls inside one transaction (e.g. a future
   shop command might do `change_cash(-price)` and `add_inventory(item)`
   atomically — both succeed or neither does).

2. **Auto-registration.** `get_or_create_user` silently creates a row on
   first contact. The user never sees a "please register first" wall.

3. **Audit-on-write.** Every cash mutation records a row in `transactions`.
   Past balance state is reconstructible by summing deltas, which is
   useful for debugging and for `/balance-history` later.

4. **Domain errors are typed.** Cogs catch `InsufficientFundsError` and friends
   and turn them into user-facing messages. Don't leak SQLAlchemy errors
   to the user.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Transaction, User
from . import leaderboard

# --------------------------------------------------------------------------- #
# Domain errors
# --------------------------------------------------------------------------- #


class EconomyError(Exception):
    """Base class for economy-layer errors."""


class InsufficientFundsError(EconomyError):
    """User attempted to spend more cash than they have."""

    def __init__(self, *, have: int, need: int):
        self.have = have
        self.need = need
        super().__init__(f"insufficient funds: have {have}, need {need}")


class InvalidAmountError(EconomyError):
    """Caller passed a non-positive or otherwise invalid amount."""


class BalanceOverflowError(EconomyError):
    """A credit would push cash past what the INTEGER column can hold."""

    def __init__(self, *, have: int, delta: int):
        self.have = have
        self.delta = delta
        super().__init__(f"balance overflow: have {have}, delta {delta}, cap {MAX_CASH}")


# `users.cash` and `transactions.delta` are Postgres INTEGER (int4). A write
# past this would fail in the database with a raw DataError instead of a
# domain error the cogs can render.
MAX_CASH = 2**31 - 1


# --------------------------------------------------------------------------- #
# User lifecycle
# --------------------------------------------------------------------------- #


async def get_or_create_user(session: AsyncSession, discord_id: int) -> User:
    """Return the User row for `discord_id`, creating it if it doesn't exist.

    First-contact creation. The session is NOT committed here — the caller's
    `async with get_session()` block does that on clean exit.
    """
    user = await session.get(User, discord_id)
    if user is None:
        user = User(discord_id=discord_id, cash=0, bank=0)
        session.add(user)
        # flush() pushes the INSERT to the DB without committing the
        # transaction, so created_at / updated_at get populated and any
        # subsequent reads in this session see the row.
        await session.flush()
    return user


async def lock_user(session: AsyncSession, discord_id: int) -> User:
    """Return the User row locked with SELECT ... FOR UPDATE, fresh from the DB.

    Every read-check-write on a balance goes through this, so two commands
    from the same user (or a thief and a victim) running at the same time
    queue on the row instead of both reading the same stale balance and
    both spending it. `populate_existing` makes the locked read overwrite
    any copy already in the session's identity map.
    """
    await get_or_create_user(session, discord_id)
    user = await session.get(User, discord_id, with_for_update=True, populate_existing=True)
    assert user is not None  # just created or already present
    return user


# --------------------------------------------------------------------------- #
# Cash mutations
# --------------------------------------------------------------------------- #


async def change_cash(
    session: AsyncSession,
    discord_id: int,
    delta: int,
    *,
    reason: str,
) -> int:
    """Apply a signed cash delta to a user, record an audit row, return new balance.

    Args:
        session: Active DB session.
        discord_id: Target user's Discord snowflake.
        delta: Signed integer. Positive credits, negative debits.
        reason: Short machine-readable label, e.g. "work", "coinflip_win".
            Stored in `transactions.reason` for filtering.

    Raises:
        InvalidAmountError: delta is 0. Zero-delta calls are bugs (no-ops shouldn't
            create transaction rows).
        InsufficientFundsError: delta would push the user's cash below zero.
        BalanceOverflowError: delta would push cash past MAX_CASH.
    """
    if delta == 0:
        raise InvalidAmountError("delta=0 is a bug — refusing to write a no-op transaction")

    user = await lock_user(session, discord_id)
    new_cash = user.cash + delta
    if new_cash < 0:
        raise InsufficientFundsError(have=user.cash, need=-delta)
    if new_cash > MAX_CASH:
        raise BalanceOverflowError(have=user.cash, delta=delta)

    user.cash = new_cash
    session.add(
        Transaction(
            user_discord_id=discord_id,
            delta=delta,
            reason=reason,
        )
    )

    # Keep the leaderboard ZSET in step with the DB. Soft-fails when Redis
    # isn't initialized (alembic, plain economy tests), so callers don't
    # have to know whether Redis is up. See services.leaderboard.sync_user.
    await leaderboard.sync_user(session, discord_id)

    return new_cash


async def settle_wager(
    session: AsyncSession,
    discord_id: int,
    *,
    wager: int,
    delta: int,
    reason: str,
) -> int:
    """Settle one game round: the player must cover `wager`, then `delta` applies.

    `delta` is the signed net result (-wager on a loss, a profit on a win,
    0 on a push). The balance check runs on the locked row BEFORE any
    outcome is applied, so a player can't win a bet they couldn't have
    paid for had they lost. Returns the new balance.

    Raises:
        InvalidAmountError: wager <= 0.
        InsufficientFundsError: cash < wager.
        BalanceOverflowError: a win would push cash past MAX_CASH.
    """
    if wager <= 0:
        raise InvalidAmountError(f"wager must be positive, got {wager}")

    user = await lock_user(session, discord_id)
    if user.cash < wager:
        raise InsufficientFundsError(have=user.cash, need=wager)
    if delta == 0:
        return user.cash
    return await change_cash(session, discord_id, delta, reason=reason)
