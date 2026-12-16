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

from vixen.models import InventoryItem, User
from vixen.services.economy import InsufficientFundsError, change_cash
from vixen.services.shop import InsufficientItemsError, add_item, buy_item, sell_item


async def _race(url: str, work) -> list[BaseException | None]:  # type: ignore[no-untyped-def]
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def one() -> BaseException | None:
        try:
            async with factory() as s, s.begin():
                await work(s)
                await asyncio.sleep(0.05)  # hold the lock while the other tries
        except (InsufficientFundsError, InsufficientItemsError) as e:
            return e
        return None

    try:
        return await asyncio.gather(one(), one())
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
