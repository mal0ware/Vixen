"""End-to-end runs of the cogs with stand-in Discord objects and a SQLite database.

No network and no gateway: Discord objects are MagicMocks built with
`spec=discord.X`, so the cogs' isinstance checks pass, and their async methods
are AsyncMocks we can inspect. The database is SQLite in memory, swapped in for
`vixen.db.get_session`. Each test plays one real scenario through the cog's own
event handlers.
"""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

pytest.importorskip("aiosqlite")

from vixen.models import Base  # noqa: E402
from vixen.services import community_store as cs  # noqa: E402

OWNER = 662660031606423553
GUILD = 1419755237308104766


# ---------------------------------------------------------------- database


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def get_session():
        async with maker() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    import cogs.community as community

    monkeypatch.setattr(community, "get_session", get_session)
    yield get_session
    await engine.dispose()


@pytest.fixture(autouse=True)
def owner_env(monkeypatch):
    from vixen.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("OWNER_USER_ID", str(OWNER))
    monkeypatch.setenv("CLAUDE_MANAGED_GUILDS", str(GUILD))
    yield
    get_settings.cache_clear()


# ---------------------------------------------------------------- fake Discord


class Role(SimpleNamespace):
    """Comparable like discord.Role (by position)."""

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other):
        return getattr(other, "id", None) == self.id

    def is_default(self):
        """Like discord.Role: @everyone shares the server's id."""
        return self.id == GUILD


def role(rid, name, position, perms=0, managed=False):
    return Role(
        id=rid,
        name=name,
        position=position,
        permissions=discord.Permissions(perms),
        managed=managed,
        mention=f"<@&{rid}>",
        members=[],
    )


def text_channel(cid, name, guild, everyone_can_view=True):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id, ch.name, ch.guild = cid, name, guild
    ch.mention = f"<#{cid}>"
    ch.__str__ = lambda self: name
    ch.send = AsyncMock(return_value=MagicMock(id=cid * 10))
    ch.permissions_for = MagicMock(
        return_value=discord.Permissions(
            view_channel=everyone_can_view,
            create_private_threads=True,
            send_messages_in_threads=True,
        )
    )
    return ch


def member(uid, name, guild, roles=(), bot=False, perms=0):
    m = MagicMock(spec=discord.Member)
    m.id, m.name, m.display_name, m.bot, m.guild = uid, name, name, bot, guild
    m.mention = f"<@{uid}>"
    m.__str__ = lambda self: name
    m.roles = list(roles)
    m.top_role = max(roles, key=lambda r: r.position) if roles else guild.default_role
    m.guild_permissions = discord.Permissions(perms)
    m.created_at = datetime.now(UTC) - timedelta(days=400)

    async def add_roles(*rs, reason=None):
        m.roles.extend(r for r in rs if r not in m.roles)

    async def remove_roles(*rs, reason=None):
        for r in rs:
            if r in m.roles:
                m.roles.remove(r)

    m.add_roles = AsyncMock(side_effect=add_roles)
    m.remove_roles = AsyncMock(side_effect=remove_roles)
    m.timeout = AsyncMock()
    m.send = AsyncMock()
    return m


def make_guild():
    g = MagicMock(spec=discord.Guild)
    g.id, g.name, g.owner_id, g.member_count = GUILD, "MΛL's server", OWNER, 3
    g.default_role = role(GUILD, "@everyone", 0)
    staff = role(10, "Moderator", 5, perms=discord.Permissions(manage_messages=True).value)
    reward = role(20, "Contributor", 3)
    member_role = role(30, "Member", 1)
    azure = role(40, "Color: Azure", 2)
    teal = role(41, "Color: Teal", 2)
    vixen_role = role(50, "Vixen", 9, perms=discord.Permissions(manage_roles=True).value)
    g.roles = [g.default_role, member_role, azure, teal, reward, staff, vixen_role]
    g.me = member(933495129535307816, "Vixen", g, [vixen_role], bot=True)
    g.me.guild_permissions = discord.Permissions(
        manage_roles=True, manage_channels=True, manage_messages=True
    )
    chans = {
        "general": text_channel(100, "general", g),
        "mod-log": text_channel(101, "mod-log", g, everyone_can_view=False),
        "help-desk": text_channel(102, "help-desk", g),
        "welcome": text_channel(103, "welcome", g),
    }
    g.text = chans
    g.channels = list(chans.values())
    by_id = {c.id: c for c in chans.values()}
    g.get_channel = MagicMock(side_effect=lambda cid: by_id.get(cid))
    g.get_role = MagicMock(side_effect=lambda rid: next((r for r in g.roles if r.id == rid), None))
    g.staff, g.reward, g.member_role, g.azure, g.teal = staff, reward, member_role, azure, teal
    staff.members = []
    return g


def message(mid, author, channel, content, mentions=0):
    m = MagicMock(spec=discord.Message)
    m.id, m.author, m.channel, m.guild, m.content = mid, author, channel, channel.guild, content
    m.raw_mentions = list(range(mentions))
    m.raw_role_mentions = []
    m.mentions = []
    m.reference = None
    m.jump_url = f"https://discord.com/channels/{channel.guild.id}/{channel.id}/{mid}"
    m.delete = AsyncMock()
    m.reply = AsyncMock()
    channel.permissions_for = MagicMock(
        side_effect=lambda who: discord.Permissions(
            view_channel=True,
            create_private_threads=True,
            send_messages_in_threads=True,
            manage_messages=bool(
                getattr(who, "guild_permissions", discord.Permissions()).manage_messages
            ),
        )
    )
    return m


def interaction(guild, user, custom_id, channel=None):
    i = MagicMock(spec=discord.Interaction)
    i.type = discord.InteractionType.component
    i.data = {"custom_id": custom_id}
    i.guild, i.guild_id, i.user, i.channel = guild, guild.id, user, channel
    i.response = MagicMock()
    i.response.defer = AsyncMock()
    i.response.send_message = AsyncMock()
    i.response.is_done = MagicMock(return_value=True)
    i.followup = MagicMock()
    i.followup.send = AsyncMock()
    return i


def sent_texts(mock: AsyncMock) -> list[str]:
    out = []
    for call in mock.call_args_list:
        if call.args:
            out.append(str(call.args[0]))
        elif "content" in call.kwargs:
            out.append(str(call.kwargs["content"]))
        elif "embed" in call.kwargs:
            out.append(call.kwargs["embed"].title or "")
    return out


@pytest_asyncio.fixture
async def community(db):
    from cogs.community import Community

    g = make_guild()
    bot = MagicMock()
    bot.get_channel = MagicMock(side_effect=lambda cid: g.get_channel(cid))
    cog = Community(bot)
    cog.cog_unload()  # stop the background loops; the tests drive them by hand
    async with db() as s:
        await cs.set_config(
            s,
            GUILD,
            modlog_channel_id=101,
            automod_enabled=True,
            levels_enabled=True,
            ticket_channel_id=102,
            ticket_staff_role_id=10,
            welcome_channel_id=103,
            autorole_id=30,
        )
        await cs.set_reward(s, GUILD, 1, 20)
    return cog, g


# ---------------------------------------------------------------- scenarios


async def test_spam_burst_one_case_then_mute_and_no_double_log(community, db):
    cog, g = community
    spammer = member(5, "spammer", g, [g.member_role])
    ch = g.text["general"]
    msgs = [message(1000 + i, spammer, ch, f"buy now {i}") for i in range(10)]
    for m in msgs:
        await cog.on_message(m)
    deleted = [m for m in msgs if m.delete.await_count]
    assert len(deleted) == 4  # the 7th triggers, then 8-10 are deleted while muted
    async with db() as s:
        cases = await cs.cases_for(s, GUILD, 5)
    assert [c.action for c in cases] == ["automod"]  # one case per burst
    spammer.timeout.assert_not_awaited()  # Vixen has no Moderate Members here
    log_before = g.text["mod-log"].send.await_count
    for m in deleted:
        await cog.on_message_delete(m)  # Vixen's own deletes aren't logged again
    assert g.text["mod-log"].send.await_count == log_before


async def test_invite_link_removed_but_staff_exempt(community):
    cog, g = community
    user = member(6, "user", g, [g.member_role])
    mod = member(7, "mod", g, [g.staff], perms=discord.Permissions(manage_messages=True).value)
    ch = g.text["general"]
    bad = message(2000, user, ch, "join discord.gg/abc")
    ok = message(2001, mod, ch, "join discord.gg/abc")
    await cog.on_message(bad)
    await cog.on_message(ok)
    bad.delete.assert_awaited_once()
    ok.delete.assert_not_awaited()


async def test_level_up_gives_reward_and_announces(community, monkeypatch):
    cog, g = community
    from vixen.services import leveling

    monkeypatch.setattr(leveling, "COOLDOWN_S", 0.0)
    monkeypatch.setattr(leveling, "award", lambda last, now, rng=None: 60)
    user = member(8, "chatty", g, [g.member_role])
    ch = g.text["general"]
    for i in range(2):
        await cog.on_message(message(3000 + i, user, ch, f"hello there friend {i}"))
    assert g.reward in user.roles  # level 1 reached at 120 XP
    assert any("reached level 1" in t for t in sent_texts(ch.send))


async def test_join_welcome_autorole_and_raid_pause(community):
    cog, g = community
    newcomer = member(9, "newbie", g, [])
    await cog.on_member_join(newcomer)
    assert g.member_role in newcomer.roles
    assert g.text["welcome"].send.await_count == 1
    # A flood of joins: the alert goes out once and welcomes stop.
    for i in range(12):
        await cog.on_member_join(member(500 + i, f"raider{i}", g, []))
    titles = sent_texts(g.text["mod-log"].send)
    assert titles.count("Possible raid") == 1
    assert g.text["welcome"].send.await_count < 8


async def test_ticket_open_double_click_and_close(community, db):
    cog, g = community
    user = member(11, "asker", g, [g.member_role])
    other = member(12, "nosy", g, [g.member_role])
    parent = g.text["help-desk"]
    thread = MagicMock(spec=discord.Thread)
    thread.id, thread.mention, thread.guild = 9001, "<#9001>", g
    thread.type = discord.ChannelType.private_thread
    thread.add_user, thread.send, thread.edit = AsyncMock(), AsyncMock(), AsyncMock()
    thread.permissions_for = MagicMock(return_value=discord.Permissions.none())

    async def history(**kw):
        for text in ("I need help", "sure"):
            yield SimpleNamespace(created_at=datetime.now(UTC), author="someone", content=text)

    thread.history = history
    parent.create_thread = AsyncMock(return_value=thread)

    first = interaction(g, user, "vixen:ticket:open")
    await cog.on_interaction(first)
    assert "ticket is open" in first.followup.send.call_args.args[0]
    thread.add_user.assert_any_await(user)

    again = interaction(g, user, "vixen:ticket:open")
    await cog.on_interaction(again)
    assert "already have" in again.followup.send.call_args.args[0]
    assert parent.create_thread.await_count == 1

    nope = interaction(g, other, "vixen:ticket:close", channel=thread)
    await cog.on_interaction(nope)
    assert "Only the person" in nope.response.send_message.call_args.args[0]

    close = interaction(g, user, "vixen:ticket:close", channel=thread)
    await cog.on_interaction(close)
    thread.edit.assert_awaited_with(archived=True, locked=False)
    log_call = g.text["mod-log"].send.call_args
    assert log_call.kwargs["file"].filename == "ticket-0001.txt"

    # Cooldown: a new ticket right after closing is refused.
    later = interaction(g, user, "vixen:ticket:open")
    await cog.on_interaction(later)
    assert "minute" in later.followup.send.call_args.args[0]


async def test_scheduler_catch_up_posts_once(community, db):
    cog, g = community
    now = datetime.now(UTC)
    async with db() as s:
        await cs.schedule_post(
            s,
            GUILD,
            100,
            OWNER,
            now - timedelta(minutes=10),
            content="daily note",
            repeat=timedelta(hours=1),
        )
        await cs.schedule_post(s, GUILD, 100, OWNER, now - timedelta(hours=3), content="stale")
    await cog.scheduler.coro(cog)
    await cog.scheduler.coro(cog)
    assert sent_texts(g.text["general"].send) == ["daily note"]


async def test_colour_picker_toggle(db):
    from cogs.roles import RolesCog

    g = make_guild()
    cog = RolesCog(MagicMock())
    user = member(13, "colourful", g, [g.member_role])
    i = interaction(g, user, f"vixen:color:{g.azure.id}")
    i.response.is_done = MagicMock(return_value=False)
    await cog.on_interaction(i)
    assert g.azure in user.roles
    i2 = interaction(g, user, f"vixen:color:{g.teal.id}")
    await cog.on_interaction(i2)
    assert g.teal in user.roles and g.azure not in user.roles
    # A crafted ID for a non-colour role grants nothing.
    i3 = interaction(g, user, f"vixen:color:{g.staff.id}")
    await cog.on_interaction(i3)
    assert g.staff not in user.roles


async def test_bridge_owner_plan_and_stranger_reply(monkeypatch):
    from cogs.claude_bridge import ClaudeBridge, Pending

    g = make_guild()
    g.create_text_channel = AsyncMock()
    bot = MagicMock()
    bot.user = SimpleNamespace(id=933495129535307816)
    bot.guilds = [g]
    bot.get_guild = MagicMock(return_value=g)
    cog = ClaudeBridge(bot)
    assert cog.owner_id == OWNER and cog.managed == {GUILD}
    plan = {
        "reply": "Here is the plan.",
        "guild": None,
        "actions": [
            {"op": "create_text_channel", "name": "scratch"},
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "@everyone",
                "allow": ["send_messages"],
            },
        ],
    }
    cog.ask_claude = AsyncMock(return_value=plan)
    ch = g.text["general"]
    ch.typing = MagicMock(return_value=AsyncMock())

    owner = member(OWNER, "mal", g, [])
    m = message(4000, owner, ch, "<@933495129535307816> make a channel")
    m.mentions = [bot.user]
    await cog.on_message(m)
    reply = m.reply.call_args
    # A grant to @everyone is refused before the plan is shown, so nothing can run.
    assert "Refused at step 2" in reply.args[0] and "@everyone" in reply.args[0]
    assert reply.kwargs.get("view") is None
    g.create_text_channel.assert_not_awaited()

    # Even handed straight to apply, unchecked steps are refused and nothing is made.
    results = await cog.apply(Pending(GUILD, plan["actions"]))
    assert all("FAILED" in r and "not checked" in r for r in results)
    g.create_text_channel.assert_not_awaited()

    stranger = member(77, "stranger", g, [])
    m2 = message(4001, stranger, ch, "<@933495129535307816> delete everything")
    m2.mentions = [bot.user]
    cog.ask_claude.reset_mock()
    await cog.on_message(m2)
    cog.ask_claude.assert_not_awaited()
    assert "only take requests from my owner" in m2.reply.call_args.args[0]
