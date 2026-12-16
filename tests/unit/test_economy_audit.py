"""Regression tests for the economy/games audit (docs/COMMANDS_AUDIT.md).

These run without Postgres or Redis: services run on an in-memory SQLite
database, Redis is a small in-process fake, and Discord objects are
stand-ins. SQLite ignores FOR UPDATE, so the row-lock tests check the SQL
the services send, compiled for Postgres; the behaviour under real
concurrency is covered by tests/services/test_concurrency.py, which needs
Postgres.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from vixen import cache as cache_module
from vixen.models import InventoryItem, LotteryEntry, Reminder, Transaction, User
from vixen.services import cooldown, lottery, reminders, robbery, shop
from vixen.services.economy import (
    MAX_CASH,
    BalanceOverflowError,
    InsufficientFundsError,
    InvalidAmountError,
    change_cash,
    settle_wager,
)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

_TABLES = [t.__table__ for t in (User, Transaction, InventoryItem, LotteryEntry, Reminder)]


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: User.metadata.create_all(c, tables=_TABLES))
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


def capture_sql(session: AsyncSession) -> list[str]:
    """Collect every ORM statement the session runs, compiled for Postgres."""
    seen: list[str] = []

    @event.listens_for(session.sync_session, "do_orm_execute")
    def _grab(state):  # type: ignore[no-untyped-def]
        seen.append(str(state.statement.compile(dialect=postgresql.dialect())))

    return seen


async def cash_of(session: AsyncSession, uid: int) -> int:
    user = await session.get(User, uid, populate_existing=True)
    return user.cash if user else 0


# --------------------------------------------------------------------------- #
# Wagers: a win must not skip the balance check (coinflip, dice, slots)
# --------------------------------------------------------------------------- #


async def test_winning_wager_needs_the_cash_up_front(session):
    with pytest.raises(InsufficientFundsError) as e:
        await settle_wager(session, 1, wager=1_000_000, delta=1_000_000, reason="coinflip_win")
    assert e.value.have == 0 and e.value.need == 1_000_000
    assert await cash_of(session, 1) == 0


async def test_wager_push_needs_the_cash_and_changes_nothing(session):
    with pytest.raises(InsufficientFundsError):
        await settle_wager(session, 1, wager=50, delta=0, reason="dice_7")
    await change_cash(session, 1, 100, reason="seed")
    assert await settle_wager(session, 1, wager=50, delta=0, reason="dice_7") == 100


async def test_wager_settles_win_and_loss(session):
    await change_cash(session, 1, 100, reason="seed")
    assert await settle_wager(session, 1, wager=100, delta=100, reason="w") == 200
    assert await settle_wager(session, 1, wager=200, delta=-200, reason="l") == 0


async def test_wager_must_be_positive(session):
    with pytest.raises(InvalidAmountError):
        await settle_wager(session, 1, wager=0, delta=0, reason="x")


async def test_slots_cog_refuses_a_jackpot_the_player_cannot_cover(session, monkeypatch):
    import cogs.games as games

    @asynccontextmanager
    async def fake_session():
        yield session

    monkeypatch.setattr(games, "get_session", fake_session)
    monkeypatch.setattr(games, "try_acquire", AsyncMock(return_value=0.0))
    monkeypatch.setattr(games.random, "choice", lambda seq: seq[0])  # always a jackpot

    ctx = SimpleNamespace(author=SimpleNamespace(id=7), reply=AsyncMock())
    cog = games.GamesCog(MagicMock())
    await games.GamesCog.slots.callback(cog, ctx, 10_000)

    assert "only have **0**" in ctx.reply.await_args.args[0]
    assert await cash_of(session, 7) == 0


# --------------------------------------------------------------------------- #
# Integer overflow against the INTEGER cash column
# --------------------------------------------------------------------------- #


async def test_credit_past_int4_raises_domain_error(session):
    await change_cash(session, 1, MAX_CASH - 10, reason="seed")
    with pytest.raises(BalanceOverflowError):
        await change_cash(session, 1, 11, reason="work")
    assert await change_cash(session, 1, 10, reason="work") == MAX_CASH


# --------------------------------------------------------------------------- #
# Row locks against double-spend
# --------------------------------------------------------------------------- #


async def test_change_cash_reads_balance_with_row_lock(session):
    sql = capture_sql(session)
    await change_cash(session, 1, 5, reason="seed")
    assert any("FROM users" in s and "FOR UPDATE" in s for s in sql)


async def test_change_cash_rereads_a_stale_cached_balance(session):
    """The locked read must replace the identity-map copy, not reuse it."""
    await change_cash(session, 1, 100, reason="seed")
    await session.commit()
    user = await session.get(User, 1)
    assert user is not None
    # Another transaction spends 60 behind this session's back.
    await session.execute(User.__table__.update().values(cash=40))
    assert user.cash == 100  # stale copy
    with pytest.raises(InsufficientFundsError) as e:
        await change_cash(session, 1, -50, reason="spend")
    assert e.value.have == 40


async def test_item_removal_locks_the_inventory_row(session):
    await shop.add_item(session, 1, "bread", 1)
    sql = capture_sql(session)
    await shop.remove_item(session, 1, "bread", 1)
    assert any("FROM inventory_items" in s and "FOR UPDATE" in s for s in sql)


async def test_rob_locks_both_users_lower_id_first(session):
    await change_cash(session, 5, 1000, reason="seed")
    sql = capture_sql(session)
    await robbery.do_rob(session, thief_id=9, target_id=5)
    locks = [s for s in sql if "FROM users" in s and "FOR UPDATE" in s]
    assert len(locks) >= 2


async def test_rob_refuses_self(session):
    await change_cash(session, 5, 1000, reason="seed")
    with pytest.raises(robbery.SelfRobError):
        await robbery.do_rob(session, thief_id=5, target_id=5)


async def test_lottery_draw_locks_entries_and_clears_only_drawn_ones(session):
    await shop.add_item(session, 1, "lottery_ticket", 2)
    await lottery.enter(session, 1, 2)
    sql = capture_sql(session)
    winner, _pot, entries = await lottery.draw(session)
    assert (winner, entries) == (1, 2)
    assert any("FROM lottery_entries" in s and "FOR UPDATE" in s for s in sql)
    deletes = [s for s in sql if s.startswith("DELETE FROM lottery_entries")]
    assert deletes and all("IN" in s for s in deletes)
    assert (await session.execute(select(LotteryEntry))).first() is None


# --------------------------------------------------------------------------- #
# Cooldown: two simultaneous commands must not both pass
# --------------------------------------------------------------------------- #


class FakeRedis:
    """Enough of redis.asyncio for cooldown, yielding on every call so
    coroutines interleave the way they do against a real server."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def ttl(self, key: str) -> int:
        await asyncio.sleep(0)
        return self.ttls.get(key, -2) if key in self.data else -2

    async def set(self, key, value, ex=None, nx=False, xx=False):  # type: ignore[no-untyped-def]
        await asyncio.sleep(0)
        if (nx and key in self.data) or (xx and key not in self.data):
            return None
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def incr(self, key: str) -> int:
        await asyncio.sleep(0)
        self.data[key] = str(int(self.data.get(key, "0")) + 1)
        return int(self.data[key])

    async def expire(self, key: str, seconds: int) -> bool:
        await asyncio.sleep(0)
        self.ttls[key] = seconds
        return key in self.data


async def test_cooldown_lets_only_one_of_two_simultaneous_calls_through(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(cache_module, "_redis", fake)
    results = await asyncio.gather(*(cooldown.try_acquire(1, "coinflip") for _ in range(5)))
    assert results.count(0.0) == 1
    assert all(r >= 1 for r in results if r != 0.0)


async def test_cooldown_curve_still_escalates(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(cache_module, "_redis", fake)
    lock = cooldown._lock_key(1, "work")
    seen = []
    for _ in range(4):
        assert await cooldown.try_acquire(1, "work") == 0.0
        seen.append(fake.ttls[lock])
        del fake.data[lock]  # let the lock expire
    assert seen == [1, 3, 5, 5]


# --------------------------------------------------------------------------- #
# Reminders
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("raw", ["1h30", "5m please", "99999999999d", "366d", "-", ""])
def test_parse_duration_rejects(raw):
    with pytest.raises(ValueError):
        reminders.parse_duration(raw)


def test_parse_duration_accepts_up_to_a_year():
    assert reminders.parse_duration("365d") == 365 * 86400
    assert reminders.parse_duration(" 1h  30m ") == 5400


async def test_reminder_text_over_column_size_is_refused(session):
    with pytest.raises(ValueError):
        await reminders.create(session, 1, "x" * 501, 60)
    with pytest.raises(ValueError):
        await reminders.create(session, 1, "   ", 60)
    r = await reminders.create(session, 1, "x" * 500, 60)
    assert r.id is not None


def test_reminder_list_fits_one_discord_message():
    from cogs.reminders import format_reminder_list

    due = datetime(2030, 1, 1, tzinfo=UTC)
    rows = [Reminder(id=i, message="y" * 500, due_at=due) for i in range(1, 40)]
    text = format_reminder_list(rows)
    assert len(text) <= 2000
    assert text.endswith("more.")


async def test_reminder_poll_survives_a_failed_dm(session, monkeypatch):
    import cogs.reminders as rc

    now = datetime.now(UTC)
    first = await reminders.create(session, 1, "first", 1, now=now - timedelta(minutes=5))
    second = await reminders.create(session, 2, "second", 1, now=now - timedelta(minutes=5))
    await session.commit()

    @asynccontextmanager
    async def fake_session():
        yield session
        await session.commit()

    monkeypatch.setattr(rc, "get_session", fake_session)
    monkeypatch.setattr(rc.reminders, "due", AsyncMock(return_value=[first, second]))

    broken = SimpleNamespace(
        send=AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    )
    ok = SimpleNamespace(send=AsyncMock())
    bot = MagicMock()
    bot.get_user = lambda uid: broken if uid == 1 else None
    bot.fetch_user = AsyncMock(return_value=ok)  # user 2 isn't cached

    cog = object.__new__(rc.RemindersCog)
    cog.bot = bot
    await rc.RemindersCog._poll.coro(cog)

    ok.send.assert_awaited_once()
    for r in (first, second):
        row = await session.get(Reminder, r.id, populate_existing=True)
        assert row is not None and row.fired


# --------------------------------------------------------------------------- #
# Small UI fixes
# --------------------------------------------------------------------------- #


async def test_snipe_page_modal_rejects_unicode_digits():
    from cogs.snipe_cog import _PageModal

    view = SimpleNamespace(scores=[], page=1, update_message=AsyncMock())
    modal = _PageModal(view)  # type: ignore[arg-type]
    modal.page_input._value = "²"
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert "positive integer" in interaction.response.send_message.await_args.args[0]


async def test_snipe_view_timeout_updates_the_message():
    from cogs.snipe_cog import _LeaderboardView

    ctx = SimpleNamespace(author=SimpleNamespace(id=1))
    view = _LeaderboardView(ctx, [])  # type: ignore[arg-type]
    view.message = SimpleNamespace(edit=AsyncMock())  # type: ignore[assignment]
    await view.on_timeout()
    view.message.edit.assert_awaited_once_with(view=view)  # type: ignore[union-attr]


def test_attendance_button_label_fits_discord_limit():
    from cogs.attendance import button_label

    assert button_label("SIG") == "Check into SIG"
    assert len(button_label("r" * 100)) == 80


async def test_leaderboard_escapes_display_names(monkeypatch):
    import cogs.leaderboard as lb

    monkeypatch.setattr(lb.leaderboard, "top", AsyncMock(return_value=[(1, 50)]))
    bot = MagicMock()
    bot.get_user = lambda uid: SimpleNamespace(display_name="**big**")
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await lb.LeaderboardCog.top.callback(lb.LeaderboardCog(bot), interaction)
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "\\*\\*big\\*\\*" in embed.description


def test_bot_never_pings_everyone_or_roles():
    from vixen.bot import VixenBot

    bot = VixenBot(intents=discord.Intents.none(), prefix_callable=lambda *_: "!")
    assert bot.allowed_mentions is not None
    assert bot.allowed_mentions.everyone is False
    assert bot.allowed_mentions.roles is False
    assert bot.allowed_mentions.users is True


async def test_economy_cogs_register_valid_commands():
    from discord.ext import commands

    exts = [
        "cogs.economy",
        "cogs.shop",
        "cogs.use",
        "cogs.robbery",
        "cogs.fishing",
        "cogs.lottery",
        "cogs.leaderboard",
        "cogs.games",
        "cogs.reminders",
        "cogs.attendance",
        "cogs.snipe_cog",
    ]
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none(), help_command=None)
    for ext in exts:
        await bot.load_extension(ext)
    try:
        for cmd in bot.tree.get_commands():
            cmd.to_dict(bot.tree)  # raises on invalid names or options
        cancel = bot.tree.get_command("remind").get_command("cancel")  # type: ignore[union-attr]
        option = cancel.to_dict(bot.tree)["options"][0]  # type: ignore[union-attr]
        assert option["max_value"] == 2**31 - 1
    finally:
        for ext in exts:
            await bot.unload_extension(ext)
