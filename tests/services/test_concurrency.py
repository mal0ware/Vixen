"""Concurrent balance changes against real Postgres (row locks).

Needs the test Postgres on port 5433, like the rest of tests/services.
Two independent sessions race on one balance; with SELECT ... FOR UPDATE
only one of them may spend it. Before the fix both read the same balance
and both succeeded.
"""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from vixen.models import InventoryItem, LotteryEntry, User
from vixen.services import lottery
from vixen.services.economy import InsufficientFundsError, change_cash
from vixen.services.robbery import TargetBrokeError, do_rob
from vixen.services.shop import (
    InsufficientItemsError,
    add_item,
    buy_item,
    has_item,
    sell_item,
)


async def _race(url: str, work, other=None) -> list[BaseException | None]:  # type: ignore[no-untyped-def]
    """Run `work` and `other` (default: `work` again) in two sessions at once.

    Domain errors come back as results; anything else, such as Postgres
    reporting a deadlock, fails the test.
    """
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def one(job) -> BaseException | None:  # type: ignore[no-untyped-def]
        try:
            async with factory() as s, s.begin():
                await job(s)
                await asyncio.sleep(0.05)  # hold the lock while the other tries
        except (InsufficientFundsError, InsufficientItemsError, TargetBrokeError) as e:
            return e
        return None

    try:
        return list(await asyncio.gather(one(work), one(other or work)))
    finally:
        await engine.dispose()


async def test_two_buys_cannot_spend_the_same_cash(db_session: AsyncSession, _test_db_url: str):
    await change_cash(db_session, 1, 1500, reason="seed")  # one fishing rod's worth
    await db_session.commit()

    results = await _race(_test_db_url, lambda s: buy_item(s, 1, "fishing_rod", 1))

    assert sum(r is None for r in results) == 1
    user = await db_session.get(User, 1, populate_existing=True)
    assert user is not None and user.cash == 0


async def test_two_sells_cannot_sell_the_same_item(db_session: AsyncSession, _test_db_url: str):
    await add_item(db_session, 1, "padlock", 1)
    await db_session.commit()

    results = await _race(_test_db_url, lambda s: sell_item(s, 1, "padlock", 1))

    assert sum(r is None for r in results) == 1
    user = await db_session.get(User, 1, populate_existing=True)
    assert user is not None and user.cash == 625  # one sale, not two
    assert await db_session.get(InventoryItem, 1, populate_existing=True) is None


async def test_concurrent_credits_are_not_lost(db_session: AsyncSession, _test_db_url: str):
    await change_cash(db_session, 1, 10, reason="seed")
    await db_session.commit()

    await _race(_test_db_url, lambda s: change_cash(s, 1, 5, reason="work"))

    user = await db_session.get(User, 1, populate_existing=True)
    assert user is not None and user.cash == 20


async def test_sell_racing_a_rob_does_not_deadlock(db_session: AsyncSession, _test_db_url: str):
    """Target sells their padlock while being robbed.

    sell used to lock the item row then the user row, and rob the user rows
    then the item row: opposite orders, so the two could deadlock. Now both
    lock the user row first. Exactly one of them gets the padlock.
    """
    await change_cash(db_session, 2, 1000, reason="seed")
    await add_item(db_session, 2, "padlock", 1)
    await db_session.commit()

    results = await _race(
        _test_db_url,
        lambda s: sell_item(s, 2, "padlock", 1),
        lambda s: do_rob(s, thief_id=1, target_id=2),
    )

    sold = results[0] is None
    assert not await has_item(db_session, 2, "padlock")
    if not sold:
        assert isinstance(results[0], InsufficientItemsError)  # the rob used it


async def test_two_users_robbing_each_other_do_not_deadlock(
    db_session: AsyncSession, _test_db_url: str
):
    await change_cash(db_session, 1, 1000, reason="seed")
    await change_cash(db_session, 2, 1000, reason="seed")
    await db_session.commit()

    results = await _race(
        _test_db_url,
        lambda s: do_rob(s, thief_id=1, target_id=2),
        lambda s: do_rob(s, thief_id=2, target_id=1),
    )

    assert all(r is None for r in results)
    total = sum(
        u.cash
        for u in [await db_session.get(User, uid, populate_existing=True) for uid in (1, 2)]
        if u is not None
    )
    assert total <= 2000  # robs move or burn cash, never create it


async def test_lottery_draw_racing_an_enter_does_not_deadlock(
    db_session: AsyncSession, _test_db_url: str
):
    """draw locks entries then the winner's user row; enter locks user, item,
    entry. The advisory lock taken first in both keeps them from
    overlapping. Every staked ticket is either in this draw or the next."""
    await add_item(db_session, 1, "lottery_ticket", 2)
    await lottery.enter(db_session, 1, 2)
    await add_item(db_session, 1, "lottery_ticket", 1)
    await db_session.commit()

    drawn: list[tuple[int, int, int]] = []

    async def do_draw(s):  # type: ignore[no-untyped-def]
        drawn.append(await lottery.draw(s))

    results = await _race(_test_db_url, do_draw, lambda s: lottery.enter(s, 1, 1))

    assert results == [None, None]
    _, _, entries_drawn = drawn[0]
    left = await db_session.get(LotteryEntry, 1, populate_existing=True)
    assert entries_drawn + (left.tickets if left else 0) == 3
