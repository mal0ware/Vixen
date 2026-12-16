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
from vixen.services import cooldown, lottery, reminders, robbery, shop, use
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


def capture_locks(session: AsyncSession) -> list[tuple[str, list[object]]]:
    """(table, bound values) for every SELECT ... FOR UPDATE, in order."""
    seen: list[tuple[str, list[object]]] = []

    @event.listens_for(session.sync_session, "do_orm_execute")
    def _grab(state):  # type: ignore[no-untyped-def]
        compiled = state.statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        if "FOR UPDATE" not in sql:
            return
        table = sql.split("FROM ", 1)[1].split()[0]
        params = {**compiled.params, **(state.parameters or {})}
        seen.append((table, [v for v in params.values() if v is not None]))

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
    locks = capture_locks(session)
    await robbery.do_rob(session, thief_id=9, target_id=5)
    user_ids = [vals[0] for table, vals in locks if table == "users"]
    assert user_ids[:2] == [5, 9]  # target 5 before thief 9: ascending ids


async def test_rob_survives_padlock_vanishing_after_the_check(session, monkeypatch):
    """has_item said yes, but the locked removal finds none: rob goes on."""
    await change_cash(session, 5, 1000, reason="seed")
    monkeypatch.setattr(robbery, "has_item", AsyncMock(return_value=True))
    result = await robbery.do_rob(session, thief_id=9, target_id=5)
    assert result.outcome in ("succeeded", "failed")


@pytest.mark.parametrize(
    "action",
    [
        lambda s: shop.sell_item(s, 1, "bread", 1),
        lambda s: shop.buy_item(s, 1, "bread", 1),
        lambda s: use.consume_item(s, 1, "bread"),
        lambda s: lottery.enter(s, 1, 1),
    ],
    ids=["sell", "buy", "use", "lottery_enter"],
)
async def test_user_row_is_locked_before_item_rows(session, action):
    await change_cash(session, 1, 500, reason="seed")
    await shop.add_item(session, 1, "bread", 2)
    await shop.add_item(session, 1, "lottery_ticket", 2)
    locks = capture_locks(session)
    await action(session)
    tables = [table for table, _ in locks]
    assert "users" in tables and "inventory_items" in tables
    assert tables.index("users") < tables.index("inventory_items")


async def test_lottery_enter_locks_and_rereads_its_entry(session):
    await shop.add_item(session, 1, "lottery_ticket", 2)
    await lottery.enter(session, 1, 1)
    locks = capture_locks(session)
    assert await lottery.enter(session, 1, 1) == 2
    assert "lottery_entries" in [table for table, _ in locks]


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

    third = await reminders.create(session, 3, "third", 1, now=now - timedelta(minutes=5))
    await session.commit()
    monkeypatch.setattr(rc.reminders, "due", AsyncMock(return_value=[first, second, third]))

    def http_error(cls, status):  # type: ignore[no-untyped-def]
        return cls(MagicMock(status=status), "boom")

    server_error = SimpleNamespace(
        send=AsyncMock(side_effect=http_error(discord.HTTPException, 500))
    )
    dms_closed = SimpleNamespace(send=AsyncMock(side_effect=http_error(discord.Forbidden, 403)))
    ok = SimpleNamespace(send=AsyncMock())
    bot = MagicMock()
    bot.get_user = {1: server_error, 3: dms_closed}.get
    bot.fetch_user = AsyncMock(return_value=ok)  # user 2 isn't cached

    cog = object.__new__(rc.RemindersCog)
    cog.bot = bot
    await rc.RemindersCog._poll.coro(cog)

    ok.send.assert_awaited_once()

    async def fired(r: Reminder) -> bool:
        row = await session.get(Reminder, r.id, populate_existing=True)
        assert row is not None
        return row.fired

    assert not await fired(first)  # 5xx: kept for the next tick
    assert await fired(second)  # delivered
    assert await fired(third)  # DMs closed: retrying can't help


# --------------------------------------------------------------------------- #
# /rps
# --------------------------------------------------------------------------- #


async def _play_rps(session, monkeypatch, *, wager, ai_pick, pick=0):  # type: ignore[no-untyped-def]
    import cogs.view_cog as vc

    @asynccontextmanager
    async def fake_session():
        yield session

    monkeypatch.setattr(vc, "get_session", fake_session)
    monkeypatch.setattr(vc.random, "randint", lambda a, b: ai_pick)
    view = vc._RPSView(owner_id=7, wager=wager)
    button = view.children[pick]
    interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
    await button.callback(interaction)  # type: ignore[arg-type]
    return interaction.response.edit_message.await_args.kwargs["embed"].description or ""


async def test_rps_win_needs_the_cash_up_front(session, monkeypatch):
    # Player rock (0) vs scissors (2): a win.
    text = await _play_rps(session, monkeypatch, wager=5000, ai_pick=2)
    assert "only 0 cash" in text
    assert await cash_of(session, 7) == 0


async def test_rps_tie_needs_the_cash_and_win_pays(session, monkeypatch):
    assert "only 0 cash" in await _play_rps(session, monkeypatch, wager=10, ai_pick=0)
    await change_cash(session, 7, 10, reason="seed")
    assert "Wager returned" in await _play_rps(session, monkeypatch, wager=10, ai_pick=0)
    assert "Won **10**" in await _play_rps(session, monkeypatch, wager=10, ai_pick=2)
    assert await cash_of(session, 7) == 20


async def test_rps_win_past_the_cap_is_refused(session, monkeypatch):
    await change_cash(session, 7, MAX_CASH - 5, reason="seed")
    text = await _play_rps(session, monkeypatch, wager=100, ai_pick=2)
    assert "cap" in text
    assert await cash_of(session, 7) == MAX_CASH - 5


async def test_rps_timeout_updates_the_message():
    import cogs.view_cog as vc

    view = vc._RPSView(owner_id=7, wager=0)
    view.message = SimpleNamespace(edit=AsyncMock())  # type: ignore[assignment]
    await view.on_timeout()
    view.message.edit.assert_awaited_once_with(view=view)  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# Overflow is answered, not crashed, in /rob, /fish, /sell, /lottery draw
# --------------------------------------------------------------------------- #


def _overflow() -> BalanceOverflowError:
    return BalanceOverflowError(have=MAX_CASH, delta=1)


@asynccontextmanager
async def _null_session():
    yield None


async def test_rob_fish_sell_answer_an_overflow(monkeypatch):
    import cogs.fishing as fishing_cog
    import cogs.robbery as robbery_cog
    import cogs.shop as shop_cog

    for mod in (robbery_cog, fishing_cog, shop_cog):
        monkeypatch.setattr(mod, "get_session", _null_session)
        monkeypatch.setattr(mod, "try_acquire", AsyncMock(return_value=0.0))
    monkeypatch.setattr(robbery_cog, "do_rob", AsyncMock(side_effect=_overflow()))
    monkeypatch.setattr(fishing_cog, "do_fish", AsyncMock(side_effect=_overflow()))
    monkeypatch.setattr(shop_cog, "sell_item", AsyncMock(side_effect=_overflow()))

    def ctx():  # type: ignore[no-untyped-def]
        return SimpleNamespace(author=SimpleNamespace(id=1), reply=AsyncMock())

    target = SimpleNamespace(id=2, bot=False, display_name="t", mention="<@2>")
    calls = [
        (robbery_cog.RobberyCog.rob, robbery_cog.RobberyCog, (target,)),
        (fishing_cog.FishingCog.fish, fishing_cog.FishingCog, ()),
        (shop_cog.ShopCog.sell, shop_cog.ShopCog, ("bread", 1)),
    ]
    for cmd, cls, args in calls:
        c = ctx()
        await cmd.callback(cls(MagicMock()), c, *args)
        assert "cap" in c.reply.await_args.args[0], cmd.name


async def test_lottery_draw_answers_an_overflow(monkeypatch):
    import cogs.lottery as lottery_cog

    monkeypatch.setattr(lottery_cog, "get_session", _null_session)
    monkeypatch.setattr(lottery_cog, "draw", AsyncMock(side_effect=_overflow()))
    interaction = SimpleNamespace(
        guild=object(),
        user=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    cog = lottery_cog.LotteryCog(MagicMock())
    await lottery_cog.LotteryCog.draw_cmd.callback(cog, interaction)
    assert "cap" in interaction.response.send_message.await_args.args[0]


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
        "cogs.view_cog",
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


# --------------------------------------------------------------------------- #
# Round 3: poller isolation, cog-level wager refusals, lottery, mentions
# --------------------------------------------------------------------------- #


async def test_reminder_poll_isolates_each_reminder(session, monkeypatch):
    """A network error retries, an old one gives up, and a failing
    mark_fired doesn't undo the others."""
    import cogs.reminders as rc

    now = datetime.now(UTC)
    recent = now - timedelta(minutes=5)
    flaky = await reminders.create(session, 1, "flaky", 1, now=recent)
    stale = await reminders.create(session, 2, "stale", 1, now=now - timedelta(days=2))
    unmarkable = await reminders.create(session, 3, "unmarkable", 1, now=recent)
    fine = await reminders.create(session, 4, "fine", 1, now=recent)
    await session.commit()

    @asynccontextmanager
    async def fake_session():
        yield session
        await session.commit()

    real_mark = reminders.mark_fired

    async def mark(s, rid):  # type: ignore[no-untyped-def]
        if rid == unmarkable.id:
            raise RuntimeError("db hiccup")
        await real_mark(s, rid)

    monkeypatch.setattr(rc, "get_session", fake_session)
    monkeypatch.setattr(rc.reminders, "mark_fired", mark)
    monkeypatch.setattr(
        rc.reminders, "due", AsyncMock(return_value=[flaky, stale, unmarkable, fine])
    )
    network_down = SimpleNamespace(send=AsyncMock(side_effect=OSError("reset")))
    ok = SimpleNamespace(send=AsyncMock())
    bot = MagicMock()
    bot.get_user = {1: network_down, 2: network_down, 3: ok, 4: ok}.get

    cog = object.__new__(rc.RemindersCog)
    cog.bot = bot
    await rc.RemindersCog._poll.coro(cog)

    async def fired(r: Reminder) -> bool:
        row = await session.get(Reminder, r.id, populate_existing=True)
        assert row is not None
        return row.fired

    assert not await fired(flaky)  # retried next tick
    assert await fired(stale)  # 2 days overdue: given up
    assert not await fired(unmarkable)  # its mark failed...
    assert await fired(fine)  # ...without undoing this one


def _wager_ctx(uid: int = 7):  # type: ignore[no-untyped-def]
    return SimpleNamespace(author=SimpleNamespace(id=uid), reply=AsyncMock())


def _patch_cog(module, session, monkeypatch):  # type: ignore[no-untyped-def]
    @asynccontextmanager
    async def fake_session():
        yield session

    monkeypatch.setattr(module, "get_session", fake_session)
    monkeypatch.setattr(module, "try_acquire", AsyncMock(return_value=0.0))


async def test_coinflip_cog_refuses_a_win_the_player_cannot_cover(session, monkeypatch):
    import cogs.economy as eco

    _patch_cog(eco, session, monkeypatch)
    monkeypatch.setattr(eco.random, "randint", lambda a, b: 1)  # heads: a win
    ctx = _wager_ctx()
    await eco.EconomyCog.coinflip.callback(eco.EconomyCog(MagicMock()), ctx, 10_000)
    assert "only have **0**" in ctx.reply.await_args.args[0]
    assert await cash_of(session, 7) == 0


async def test_dice_cog_refuses_a_win_the_player_cannot_cover(session, monkeypatch):
    import cogs.games as games

    _patch_cog(games, session, monkeypatch)
    monkeypatch.setattr(games.random, "randint", lambda a, b: 1)  # snake eyes: 10x
    ctx = _wager_ctx()
    await games.GamesCog.dice.callback(games.GamesCog(MagicMock()), ctx, 10_000)
    assert "only have **0**" in ctx.reply.await_args.args[0]
    assert await cash_of(session, 7) == 0


async def test_work_coinflip_dice_slots_answer_an_overflow(session, monkeypatch):
    import cogs.economy as eco
    import cogs.games as games

    _patch_cog(eco, session, monkeypatch)
    _patch_cog(games, session, monkeypatch)
    # One shared `random` module: work randint(25, 125) -> 125, coinflip
    # randint(0, 1) -> 1 (heads), dice randint(1, 6) -> 1 (snake eyes).
    monkeypatch.setattr(eco.random, "randint", lambda a, b: 1 if a == 1 else b)
    monkeypatch.setattr(games.random, "choice", lambda seq: seq[0])  # slots: jackpot
    await change_cash(session, 7, MAX_CASH - 50, reason="seed")

    eco_cog, games_cog = eco.EconomyCog(MagicMock()), games.GamesCog(MagicMock())
    calls = [
        (eco.EconomyCog.work, eco_cog, ()),
        (eco.EconomyCog.coinflip, eco_cog, (100,)),
        (games.GamesCog.dice, games_cog, (100,)),
        (games.GamesCog.slots, games_cog, (100,)),
    ]
    for cmd, cog, args in calls:
        ctx = _wager_ctx()
        await cmd.callback(cog, ctx, *args)
        assert "cap" in ctx.reply.await_args.args[0], cmd.name
    assert await cash_of(session, 7) == MAX_CASH - 50


async def test_fish_locks_the_user_before_reading_the_rod(session):
    from vixen.services.fishing import do_fish

    await shop.add_item(session, 1, "fishing_rod", 1)
    locks = capture_locks(session)
    sql = capture_sql(session)
    await do_fish(session, 1)
    assert locks and locks[0][0] == "users"
    rod_read = next(i for i, s in enumerate(sql) if "FROM inventory_items" in s)
    user_lock = next(i for i, s in enumerate(sql) if "FROM users" in s and "FOR UPDATE" in s)
    assert user_lock < rod_read


async def test_enter_and_draw_take_the_lottery_lock(session, monkeypatch):
    calls: list[str] = []

    async def spy(s):  # type: ignore[no-untyped-def]
        calls.append("lock")

    monkeypatch.setattr(lottery, "_lottery_lock", spy)
    await shop.add_item(session, 1, "lottery_ticket", 1)
    await lottery.enter(session, 1, 1)
    await lottery.draw(session)
    assert calls == ["lock", "lock"]


async def test_lottery_lock_is_an_advisory_lock_on_postgres_only(session):
    pg = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        execute=AsyncMock(),
    )
    await lottery._lottery_lock(pg)  # type: ignore[arg-type]
    assert "pg_advisory_xact_lock" in str(pg.execute.await_args.args[0])
    await lottery._lottery_lock(session)  # SQLite: a no-op, must not raise


async def test_lottery_pays_a_near_cap_winner_up_to_the_cap(session):
    await change_cash(session, 1, MAX_CASH - 100, reason="seed")
    await shop.add_item(session, 1, "lottery_ticket", 2)
    await lottery.enter(session, 1, 2)  # pot 1000
    winner, paid, entries = await lottery.draw(session)
    assert (winner, paid, entries) == (1, 100, 2)
    assert await cash_of(session, 1) == MAX_CASH
    assert (await session.execute(select(LotteryEntry))).first() is None

    # Already at the cap: the draw still completes, paying nothing.
    await shop.add_item(session, 2, "lottery_ticket", 1)
    await lottery.enter(session, 2, 1)
    await change_cash(session, 2, MAX_CASH, reason="seed")
    assert await lottery.draw(session) == (2, 0, 1)


def test_bot_pings_no_users_by_default():
    from vixen.bot import VixenBot

    bot = VixenBot(intents=discord.Intents.none(), prefix_callable=lambda *_: "!")
    assert bot.allowed_mentions is not None
    assert bot.allowed_mentions.users is False
    assert bot.allowed_mentions.replied_user is True


async def test_rob_reply_pings_only_the_target(monkeypatch):
    import cogs.robbery as robbery_cog

    monkeypatch.setattr(robbery_cog, "get_session", _null_session)
    monkeypatch.setattr(robbery_cog, "try_acquire", AsyncMock(return_value=0.0))
    result = robbery.RobResult(outcome="succeeded", cash_moved=5, thief_balance=5, target_balance=0)
    monkeypatch.setattr(robbery_cog, "do_rob", AsyncMock(return_value=result))
    target = SimpleNamespace(id=2, bot=False, display_name="t", mention="<@2>")
    ctx = SimpleNamespace(author=SimpleNamespace(id=1), reply=AsyncMock())
    await robbery_cog.RobberyCog.rob.callback(robbery_cog.RobberyCog(MagicMock()), ctx, target)
    allowed = ctx.reply.await_args.kwargs["allowed_mentions"]
    assert allowed.users == [target]


async def test_lottery_winner_reply_pings_only_the_winner(monkeypatch):
    import cogs.lottery as lottery_cog

    monkeypatch.setattr(lottery_cog, "get_session", _null_session)
    monkeypatch.setattr(lottery_cog, "draw", AsyncMock(return_value=(42, 1000, 2)))
    bot = MagicMock()
    bot.get_user = lambda uid: None
    interaction = SimpleNamespace(
        guild=object(),
        user=SimpleNamespace(guild_permissions=SimpleNamespace(administrator=True)),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    await lottery_cog.LotteryCog.draw_cmd.callback(lottery_cog.LotteryCog(bot), interaction)
    allowed = interaction.response.send_message.await_args.kwargs["allowed_mentions"]
    assert [u.id for u in allowed.users] == [42]


async def test_rps_tie_without_funds_says_the_wager_is_void(session, monkeypatch):
    text = await _play_rps(session, monkeypatch, wager=10, ai_pick=0)
    assert "Wager void" in text and "No cash moved" in text
