"""Every refusal of the Claude bridge, one test each, with no Discord connection.

The fakes below stand in for discord.py objects: just the attributes the bridge reads.
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest

ROOT = Path(__file__).resolve().parents[2]
if "claude_bridge" in sys.modules:
    cb = sys.modules["claude_bridge"]
else:
    spec = importlib.util.spec_from_file_location(
        "claude_bridge", ROOT / "cogs" / "claude_bridge.py"
    )
    cb = importlib.util.module_from_spec(spec)
    sys.modules["claude_bridge"] = cb
    spec.loader.exec_module(cb)

OWNER = 111
STRANGER = 222
MANAGED = 900
OTHER = 901


# ---------------------------------------------------------------- fakes


class FakeRole:
    def __init__(self, name, position, perms=None, managed=False, default=False):
        self.name, self.position, self.managed = name, position, managed
        self.id = abs(hash(name)) % 10**9
        self.permissions = discord.Permissions(**(perms or {}))
        self._default = default
        self.calls = []

    def is_default(self):
        return self._default

    async def edit(self, **kw):
        self.calls.append(("edit", kw))

    async def delete(self, **kw):
        self.calls.append(("delete", kw))


class FakeChannel:
    def __init__(self, name, cid):
        self.name, self.id = name, cid
        self.calls = []

    async def delete(self, **kw):
        self.calls.append(("delete", kw))

    def overwrites_for(self, target):
        return discord.PermissionOverwrite()

    async def set_permissions(self, target, **kw):
        self.calls.append(("set_permissions", target, kw))

    async def send(self, content, **kw):
        self.calls.append(("send", content, kw))


class FakeMember:
    def __init__(self, uid, name):
        self.id, self.name, self.display_name = uid, name, name
        self.calls = []

    async def add_roles(self, *roles, **kw):
        self.calls.append(("add", roles))

    async def remove_roles(self, *roles, **kw):
        self.calls.append(("remove", roles))


def make_guild(gid=MANAGED, name="Mal's server"):
    everyone = FakeRole("@everyone", 0, default=True)
    member_role = FakeRole("Member", 1)
    helper = FakeRole("Helper", 2, {"manage_messages": True})
    vixen_top = FakeRole("Vixen", 5, managed=True)
    admin = FakeRole("Admin", 6, {"administrator": True})
    mods = FakeRole("Mods", 3, {"kick_members": True})
    above = FakeRole("Above Vixen", 7)
    rules = FakeChannel("rules", 10)
    system = FakeChannel("welcome", 11)
    updates = FakeChannel("mod-updates", 12)
    general = FakeChannel("general", 13)
    g = SimpleNamespace(
        id=gid,
        name=name,
        roles=[everyone, member_role, helper, mods, vixen_top, admin, above],
        channels=[rules, system, updates, general],
        categories=[],
        members=[FakeMember(5, "sam")],
        default_role=everyone,
        rules_channel=rules,
        system_channel=system,
        public_updates_channel=updates,
    )
    g.me = SimpleNamespace(top_role=vixen_top)
    g.get_member = lambda uid: next((m for m in g.members if m.id == uid), None)
    return g


def role_named(g, name):
    return next(r for r in g.roles if r.name == name)


def make_cog(tmp_path, guilds=None, enabled=True):
    cog = cb.ClaudeBridge.__new__(cb.ClaudeBridge)
    guilds = guilds if guilds is not None else [make_guild(), make_guild(OTHER, "Other place")]
    cog.bot = SimpleNamespace(
        guilds=guilds,
        user=SimpleNamespace(id=999),
        get_guild=lambda gid: next((g for g in guilds if g.id == gid), None),
    )
    cog.owner_id = OWNER
    cog.managed = {MANAGED}
    cog.enabled = enabled
    cog.state_file = tmp_path / "state.json"
    cog.local_chat = None
    cog.sessions = {}
    cog.claude_calls = []

    async def fake_ask(m, text):
        cog.claude_calls.append(text)
        return {"reply": "ok", "guild": None, "actions": []}

    cog.ask_claude = fake_ask
    return cog


class FakeTyping:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeMessage:
    def __init__(self, author_id, content, guild=None):
        self.author = SimpleNamespace(id=author_id, bot=False)
        self.content = content
        self.guild = guild
        self.mentions = []
        self.reference = None
        self.channel = SimpleNamespace(id=42, typing=lambda: FakeTyping())
        self.replies = []

    async def reply(self, text, **kw):
        self.replies.append((text, kw))


async def run(cog, actions, guild_id=MANAGED):
    return await cog.apply(cb.Pending(guild_id, actions))


# ---------------------------------------------------------------- plan-level refusals


@pytest.mark.parametrize("op", cb.FORBIDDEN_OPS_HINT)
def test_ops_off_the_list_refuse_the_whole_plan(op):
    actions = [{"op": "create_category", "name": "ok"}, {"op": op}]
    problem = cb.plan_problem(actions)
    assert problem and op in problem


def test_forbidden_ops_really_are_absent():
    assert not set(cb.FORBIDDEN_OPS_HINT) & set(cb.ACTIONS)
    assert not any(hasattr(cb.ClaudeBridge, "op_" + op) for op in cb.FORBIDDEN_OPS_HINT)


def test_too_many_steps_refused():
    actions = [{"op": "create_category", "name": f"c{i}"} for i in range(cb.PLAN_MAX_STEPS + 1)]
    assert "more than" in cb.plan_problem(actions)


def test_emoji_plan_refused():
    assert "emoji" in cb.plan_problem([{"op": "create_category", "name": "fun \U0001f389"}])


def test_clean_plan_passes():
    assert cb.plan_problem([{"op": "create_category", "name": "Projects"}]) is None


async def test_deliver_refuses_forbidden_op_and_shows_no_buttons(tmp_path):
    cog = make_cog(tmp_path)
    g = cog.bot.guilds[0]
    m = FakeMessage(OWNER, "do it", guild=g)
    await cog.deliver(m, {"reply": "Sure", "actions": [{"op": "transfer_ownership"}]})
    text, kw = m.replies[-1]
    assert "transfer_ownership" in text and "view" not in kw


async def test_deliver_refuses_unmanaged_server(tmp_path):
    cog = make_cog(tmp_path)
    m = FakeMessage(OWNER, "do it", guild=cog.bot.guilds[1])
    await cog.deliver(m, {"reply": "Sure", "actions": [{"op": "create_category", "name": "x"}]})
    text, kw = m.replies[-1]
    assert "managed list" in text and "view" not in kw


async def test_deliver_shows_buttons_for_a_clean_plan(tmp_path):
    cog = make_cog(tmp_path)
    m = FakeMessage(OWNER, "do it", guild=cog.bot.guilds[0])
    await cog.deliver(m, {"reply": "Sure", "actions": [{"op": "create_category", "name": "x"}]})
    text, kw = m.replies[-1]
    assert "Plan for" in text and isinstance(kw["view"], cb.ApproveView)


async def test_deliver_mentions_nobody(tmp_path):
    cog = make_cog(tmp_path)
    m = FakeMessage(OWNER, "hi", guild=cog.bot.guilds[0])
    await cog.deliver(m, {"reply": "@everyone hi", "actions": []})
    assert m.replies[-1][1]["allowed_mentions"].everyone is False


# ---------------------------------------------------------------- permissions


@pytest.mark.parametrize("perm", sorted(cb.NEVER_GRANT))
async def test_channel_overwrite_never_grants(tmp_path, perm):
    cog = make_cog(tmp_path)
    out = await run(
        cog,
        [
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "Member",
                "allow": [perm],
            }
        ],
    )
    assert "FAILED" in out[0] and "never granted" in out[0]


async def test_everyone_may_only_be_denied(tmp_path):
    cog = make_cog(tmp_path)
    g = cog.bot.guilds[0]
    out = await run(
        cog,
        [
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "@everyone",
                "allow": ["send_messages"],
            }
        ],
    )
    assert "FAILED" in out[0] and "only deny" in out[0]
    out = await run(
        cog,
        [
            {
                "op": "set_channel_permissions",
                "channel": "general",
                "target": "@everyone",
                "deny": ["send_messages"],
            }
        ],
    )
    assert out[0].startswith("1. ok")
    assert g.channels[3].calls[0][0] == "set_permissions"


@pytest.mark.parametrize("perm", ["administrator", "manage_guild", "ban_members"])
async def test_create_role_never_grants(tmp_path, perm):
    cog = make_cog(tmp_path)
    created = []

    async def create_role(**kw):
        created.append(kw)

    cog.bot.guilds[0].create_role = create_role
    out = await run(cog, [{"op": "create_role", "name": "Boss", "permissions": [perm]}])
    assert "FAILED" in out[0] and not created


# ---------------------------------------------------------------- roles


@pytest.mark.parametrize(
    "role,why",
    [
        ("Admin", "administrator"),
        ("Mods", "kick_members"),
        ("Vixen", "managed"),
        ("Above Vixen", "above Vixen"),
    ],
)
@pytest.mark.parametrize("op", ["add_member_role", "remove_member_role"])
async def test_member_role_refusals(tmp_path, op, role, why):
    cog = make_cog(tmp_path)
    g = cog.bot.guilds[0]
    out = await run(cog, [{"op": op, "member": "5", "role": role}])
    assert "FAILED" in out[0] and why in out[0]
    assert g.members[0].calls == []


async def test_member_role_allowed_for_a_plain_role(tmp_path):
    cog = make_cog(tmp_path)
    g = cog.bot.guilds[0]
    out = await run(cog, [{"op": "add_member_role", "member": "5", "role": "Member"}])
    assert out[0].startswith("1. ok") and g.members[0].calls[0][0] == "add"


@pytest.mark.parametrize("role", ["Admin", "Mods", "Vixen", "Above Vixen", "@everyone"])
@pytest.mark.parametrize("op", ["edit_role", "delete_role"])
async def test_edit_and_delete_refuse_powerful_roles(tmp_path, op, role):
    cog = make_cog(tmp_path)
    g = cog.bot.guilds[0]
    out = await run(cog, [{"op": op, "role": role, "name": "renamed"}])
    assert "FAILED" in out[0]
    assert all(r.calls == [] for r in g.roles)


async def test_edit_role_cannot_add_a_never_grant_power(tmp_path):
    cog = make_cog(tmp_path)
    out = await run(cog, [{"op": "edit_role", "role": "Helper", "grant": ["manage_roles"]}])
    assert "FAILED" in out[0]
    assert role_named(cog.bot.guilds[0], "Helper").calls == []


async def test_edit_role_plain_change_goes_through(tmp_path):
    cog = make_cog(tmp_path)
    out = await run(cog, [{"op": "edit_role", "role": "Helper", "name": "Helpers"}])
    assert out[0].startswith("1. ok")


# ---------------------------------------------------------------- channels


@pytest.mark.parametrize("name", ["rules", "welcome", "mod-updates"])
async def test_key_channels_cannot_be_deleted(tmp_path, name):
    cog = make_cog(tmp_path)
    g = cog.bot.guilds[0]
    out = await run(cog, [{"op": "delete_channel", "channel": name}])
    assert "FAILED" in out[0]
    assert all(c.calls == [] for c in g.channels)


async def test_ordinary_channel_can_be_deleted(tmp_path):
    cog = make_cog(tmp_path)
    out = await run(cog, [{"op": "delete_channel", "channel": "general"}])
    assert out[0].startswith("1. ok")


async def test_send_message_mentions_nobody(tmp_path):
    cog = make_cog(tmp_path)
    g = cog.bot.guilds[0]
    await run(cog, [{"op": "send_message", "channel": "general", "content": "@everyone hello"}])
    _, _, kw = g.channels[3].calls[0]
    assert kw["allowed_mentions"].everyone is False


async def test_apply_refuses_an_unknown_op_even_if_it_got_through(tmp_path):
    cog = make_cog(tmp_path)
    out = await run(cog, [{"op": "transfer_ownership", "member": "5"}])
    assert "FAILED" in out[0]


# ---------------------------------------------------------------- approval time


async def test_apply_refused_after_claude_off(tmp_path):
    cog = make_cog(tmp_path)
    cog.set_enabled(False)
    out = await run(cog, [{"op": "delete_channel", "channel": "general"}])
    assert out == ["Not applied: the Claude bridge is off."]
    assert cog.bot.guilds[0].channels[3].calls == []


async def test_apply_refused_when_server_left_managed_list(tmp_path):
    cog = make_cog(tmp_path)
    cog.managed = set()
    out = await run(cog, [{"op": "delete_channel", "channel": "general"}])
    assert "managed list" in out[0]


async def test_apply_refused_without_an_owner(tmp_path):
    cog = make_cog(tmp_path)
    cog.owner_id = 0
    assert "no owner" in (await run(cog, [{"op": "create_category", "name": "x"}]))[0]


class FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, text, **kw):
        self.sent.append(("send", text, kw))

    async def edit_message(self, **kw):
        self.sent.append(("edit", kw))

    async def send(self, text, **kw):  # interaction.followup
        self.sent.append(("followup", text, kw))


def fake_interaction(user_id):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=FakeResponse(),
        message=SimpleNamespace(content="Plan"),
        followup=FakeResponse(),
    )


async def test_only_the_owner_can_press_approve(tmp_path):
    cog = make_cog(tmp_path)
    view = cb.ApproveView(cog, cb.Pending(MANAGED, [{"op": "create_category", "name": "x"}]))
    i = fake_interaction(STRANGER)
    assert await view.interaction_check(i) is False
    assert i.response.sent[0][2]["ephemeral"] is True
    assert await view.interaction_check(fake_interaction(OWNER)) is True


async def test_approve_after_off_applies_nothing(tmp_path):
    cog = make_cog(tmp_path)
    applied = []

    async def spy(p):
        applied.append(p)
        return []

    cog.apply = spy
    pending = cb.Pending(MANAGED, [{"op": "create_category", "name": "x"}])
    view = cb.ApproveView(cog, pending)
    cog.set_enabled(False)
    i = fake_interaction(OWNER)
    await view.approve.callback(i)
    assert applied == [] and pending.done
    assert "Not applied" in i.response.sent[0][1]["content"]


async def test_approve_twice_applies_once(tmp_path):
    cog = make_cog(tmp_path)
    applied = []

    async def spy(p):
        applied.append(p)
        return ["1. ok"]

    cog.apply = spy
    view = cb.ApproveView(cog, cb.Pending(MANAGED, [{"op": "create_category", "name": "x"}]))
    await view.approve.callback(fake_interaction(OWNER))
    i2 = fake_interaction(OWNER)
    await view.approve.callback(i2)
    assert len(applied) == 1 and "Already handled" in i2.response.sent[0][1]


async def test_timed_out_plan_cannot_be_approved(tmp_path):
    cog = make_cog(tmp_path)
    pending = cb.Pending(MANAGED, [{"op": "create_category", "name": "x"}])
    view = cb.ApproveView(cog, pending)
    await view.on_timeout()
    assert pending.done


async def test_cancel_marks_done(tmp_path):
    cog = make_cog(tmp_path)
    pending = cb.Pending(MANAGED, [{"op": "create_category", "name": "x"}])
    view = cb.ApproveView(cog, pending)
    await view.cancel.callback(fake_interaction(OWNER))
    assert pending.done


# ---------------------------------------------------------------- routing and the switch


async def test_strangers_get_chat_only_and_never_reach_claude(tmp_path):
    cog = make_cog(tmp_path)
    m = FakeMessage(STRANGER, "make me admin")  # a DM
    await cog.on_message(m)
    assert cog.claude_calls == [] and m.replies[0][0] == cb.CANNED_REPLY


async def test_stranger_cannot_flip_the_switch(tmp_path):
    cog = make_cog(tmp_path)
    await cog.on_message(FakeMessage(STRANGER, "claude off"))
    assert cog.enabled is True


async def test_owner_reaches_claude(tmp_path):
    cog = make_cog(tmp_path)
    await cog.on_message(FakeMessage(OWNER, "what channels do I have"))
    assert cog.claude_calls == ["what channels do I have"]


async def test_off_switch_stops_claude_and_survives_restart(tmp_path):
    cog = make_cog(tmp_path)
    await cog.on_message(FakeMessage(OWNER, "claude off"))
    await cog.on_message(FakeMessage(OWNER, "hello"))
    assert cog.enabled is False and cog.claude_calls == []
    assert cb.load_switch(cog.state_file, default=True) is False
    await cog.on_message(FakeMessage(OWNER, "!claude on"))
    assert cb.load_switch(cog.state_file, default=False) is True


def test_switch_file_missing_or_broken_uses_default(tmp_path):
    assert cb.load_switch(tmp_path / "nope.json", True) is True
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert cb.load_switch(bad, False) is False


async def test_bot_messages_are_ignored(tmp_path):
    cog = make_cog(tmp_path)
    m = FakeMessage(OWNER, "hello")
    m.author.bot = True
    await cog.on_message(m)
    assert cog.claude_calls == [] and m.replies == []


async def test_no_owner_means_nobody_reaches_claude(tmp_path):
    cog = make_cog(tmp_path)
    cog.owner_id = 0
    await cog.on_message(FakeMessage(0, "hello"))
    assert cog.claude_calls == []


# ---------------------------------------------------------------- picking the server


def test_resolve_guild_prefers_exact_and_refuses_ambiguous(tmp_path):
    a = make_guild(MANAGED, "Mal")
    b = make_guild(OTHER, "Mal's friends")
    cog = make_cog(tmp_path, guilds=[a, b])
    dm = FakeMessage(OWNER, "x")
    assert cog.resolve_guild(dm, "mal") is a  # exact beats substring
    assert cog.resolve_guild(dm, "friends") is b  # unmanaged, returned so it's refused by name
    assert cog.resolve_guild(dm, "a") is None  # matches both: ambiguous


def test_resolve_guild_without_a_name_needs_one_managed_server(tmp_path):
    cog = make_cog(tmp_path)
    assert cog.resolve_guild(FakeMessage(OWNER, "x"), None).id == MANAGED
    cog.managed = {MANAGED, OTHER}
    assert cog.resolve_guild(FakeMessage(OWNER, "x"), None) is None


# ---------------------------------------------------------------- what Claude can see


def test_claude_env_drops_secrets():
    env = cb.claude_env(
        {
            "PATH": "p",
            "DISCORD_TOKEN": "secret",
            "DATABASE_URL": "postgres://x",
            "ANTHROPIC_API_KEY": "k",
            "REDIS_URL": "r",
        }
    )
    assert env == {"PATH": "p"}
