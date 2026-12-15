"""Talk to Claude through Vixen. Only the owner can command it.

Who gets what:
- OWNER_USER_ID (Mal), in a DM or by @mentioning / replying to Vixen:
  the message goes to a headless Claude Code call. Claude answers in text and
  may propose changes to a server. A proposal is shown as a plan with an
  Approve button. Only OWNER_USER_ID can press it, and Vixen makes the
  changes only after that press. Roles never grant this; the user ID does.
- Anyone else: a plain chat reply. No commands, no tools, no changes.

Writes are limited to servers listed in CLAUDE_MANAGED_GUILDS. Names and
topics with emoji are refused. `!claude off` / `!claude on` (owner only)
turns the bridge off and on without a restart.

Claude never sees the bot token. It gets a text snapshot of the server and
returns JSON that matches PLAN_SCHEMA; Vixen alone talks to Discord.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import discord
from discord.ext import commands

from vixen.config import get_settings
from vixen.logging import get_logger

log = get_logger(__name__)

ACTIONS = {
    "create_category": ["name"],
    "create_text_channel": ["name"],  # optional: category, topic, private_to_roles
    "create_voice_channel": ["name"],  # optional: category
    "edit_channel": ["channel"],  # optional: name, topic, category, position
    "delete_channel": ["channel"],
    "create_role": ["name"],  # optional: color, hoist, mentionable, permissions
    "edit_role": ["role"],  # optional: name, color, hoist, mentionable, permissions
    "delete_role": ["role"],
    "set_channel_permissions": ["channel", "target"],  # optional: allow, deny (permission names)
    "add_member_role": ["member", "role"],
    "remove_member_role": ["member", "role"],
    "send_message": ["channel", "content"],
}

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "guild": {"type": "string", "description": "server name the actions apply to"},
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"op": {"type": "string", "enum": list(ACTIONS)}},
                "required": ["op"],
            },
        },
    },
    "required": ["reply"],
}

SYSTEM = """You are Claude, reached through Mal's Discord bot Vixen. Only Mal can reach you here.
Answer briefly, in plain text suitable for a Discord message (under 1800 characters).
If Mal asks for a change to a Discord server, do not claim you made it. Put it in
"actions" using only these ops: {ops}. Name channels, roles and categories exactly as
they appear in the snapshot. Permission names are discord.py Permissions attribute
names (view_channel, send_messages, manage_messages, ...). Colors are hex like "#5865F2".
Never use emoji in names, topics or messages. Set "guild" to the server name.
Vixen shows your actions to Mal as a plan and runs them only after he approves.
Servers Vixen may change: {managed}.

Current state:
{snapshot}
"""

EMOJI = re.compile("[\U0001f000-\U0001faff☀-➿️‍]")


@dataclass
class Pending:
    guild_id: int
    actions: list[dict]
    done: bool = False
    results: list[str] = field(default_factory=list)


def guild_snapshot(g: discord.Guild) -> str:
    lines = [f"Server: {g.name} (members: {g.member_count})", "Roles (top first):"]
    for r in sorted(g.roles, key=lambda r: -r.position):
        perms = [p for p, v in r.permissions if v]
        lines.append(
            f"  - {r.name} color={r.color} hoist={r.hoist} perms={','.join(perms) or 'none'}"
        )
    lines.append("Channels:")
    for cat, chans in g.by_category():
        lines.append(f"  [{cat.name if cat else 'no category'}]")
        for c in chans:
            topic = getattr(c, "topic", None)
            lines.append(f"    #{c.name} ({c.type.name})" + (f" topic: {topic}" if topic else ""))
    return "\n".join(lines)


def perms_from(names: list[str] | None) -> discord.Permissions:
    p = discord.Permissions.none()
    for n in names or []:
        if hasattr(p, n):
            setattr(p, n, True)
    return p


class ApproveView(discord.ui.View):
    def __init__(self, cog: ClaudeBridge, pending: Pending):
        super().__init__(timeout=3600)
        self.cog, self.pending = cog, pending

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.cog.owner_id:
            await interaction.response.send_message(
                "Only the owner can approve this.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, _: discord.ui.Button):
        if self.pending.done:
            await interaction.response.send_message("Already handled.", ephemeral=True)
            return
        self.pending.done = True
        await interaction.response.edit_message(
            content=interaction.message.content + "\n\nApplying...", view=None
        )
        results = await self.cog.apply(self.pending)
        text = "\n".join(results)[:1900]
        await interaction.followup.send(f"Done:\n{text}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button):
        self.pending.done = True
        await interaction.response.edit_message(
            content=interaction.message.content + "\n\nCancelled.", view=None
        )


class ClaudeBridge(commands.Cog):
    def __init__(self, bot: commands.Bot):
        s = get_settings()
        self.bot = bot
        self.owner_id = int(os.environ.get("OWNER_USER_ID") or getattr(s, "owner_user_id", 0) or 0)
        managed = os.environ.get("CLAUDE_MANAGED_GUILDS", "")
        self.managed = {int(x) for x in managed.replace(" ", "").split(",") if x}
        self.enabled = os.environ.get("CLAUDE_BRIDGE", "on").lower() != "off"
        self.workdir = os.environ.get("CLAUDE_WORKDIR") or str(
            Path.home() / "Github Stuff" / "alexandria"
        )
        self.claude = shutil.which("claude") or "claude"
        self.sessions: dict[int, str] = {}  # DM/channel id -> Claude session id
        self.lock = asyncio.Lock()

    # ------------------------------------------------------------------ routing

    def addressed(self, m: discord.Message) -> bool:
        if m.guild is None:
            return True
        if self.bot.user in m.mentions:
            return True
        ref = m.reference.resolved if m.reference else None
        return isinstance(ref, discord.Message) and ref.author.id == self.bot.user.id

    @commands.Cog.listener()
    async def on_message(self, m: discord.Message):
        if m.author.bot or not self.addressed(m):
            return
        text = re.sub(rf"<@!?{self.bot.user.id}>", "", m.content).strip()
        if m.author.id != self.owner_id or not self.owner_id:
            await self.chat_only(m)
            return
        if text.lower() in ("!claude off", "claude off"):
            self.enabled = False
            await m.reply("Claude bridge is off.")
            return
        if text.lower() in ("!claude on", "claude on"):
            self.enabled = True
            await m.reply("Claude bridge is on.")
            return
        if not self.enabled or not text or text.startswith("!"):
            return
        log.info("claude_inbound", user_id=m.author.id, channel_id=m.channel.id, chars=len(text))
        async with m.channel.typing():
            try:
                out = await self.ask_claude(m, text)
            except Exception as e:
                log.exception("claude_call_failed")
                await m.reply(f"Claude call failed: {type(e).__name__}: {str(e)[:300]}")
                return
        await self.deliver(m, out)

    async def chat_only(self, m: discord.Message):
        # Placeholder for a future chat model. No tools, no commands, no changes.
        await m.reply(
            "Hey. I only take requests from my owner, but I'm around.", mention_author=False
        )

    # ------------------------------------------------------------------ claude

    def target_guilds(self, m: discord.Message) -> list[discord.Guild]:
        if m.guild:
            return [m.guild]
        return [g for g in self.bot.guilds if g.id in self.managed]

    async def ask_claude(self, m: discord.Message, text: str) -> dict:
        guilds = self.target_guilds(m)
        snapshot = "\n\n".join(guild_snapshot(g) for g in guilds) or "(no server context)"
        managed = ", ".join(g.name for g in self.bot.guilds if g.id in self.managed) or "none"
        system = SYSTEM.format(ops=", ".join(ACTIONS), managed=managed, snapshot=snapshot)
        cmd = [
            self.claude,
            "-p",
            text,
            "--output-format",
            "json",
            "--append-system-prompt",
            system,
            "--json-schema",
            json.dumps(PLAN_SCHEMA),
            "--tools",
            "Read,Grep,Glob,WebSearch,WebFetch",
            "--permission-mode",
            "dontAsk",
            # Without these the user's MCP servers and skills overflow the context window.
            "--strict-mcp-config",
            "--disable-slash-commands",
        ]
        sid = self.sessions.get(m.channel.id)
        if sid:
            cmd += ["--resume", sid]
        async with self.lock:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self.workdir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={k: v for k, v in os.environ.items() if k != "DISCORD_TOKEN"},
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=600)
        if proc.returncode != 0:
            raise RuntimeError(err.decode(errors="replace")[-400:] or f"exit {proc.returncode}")
        data = json.loads(out.decode(errors="replace"))
        if data.get("session_id"):
            self.sessions[m.channel.id] = data["session_id"]
        plan = data.get("structured_output")
        if not isinstance(plan, dict):
            try:
                plan = json.loads(data.get("result", ""))
            except (TypeError, ValueError):
                plan = {"reply": data.get("result", "")}
        return plan

    async def deliver(self, m: discord.Message, plan: dict):
        reply = (plan.get("reply") or "").strip() or "(no reply)"
        actions = [
            a for a in plan.get("actions") or [] if isinstance(a, dict) and a.get("op") in ACTIONS
        ]
        if not actions:
            await m.reply(reply[:1990], mention_author=False)
            return
        guild = self.resolve_guild(m, plan.get("guild"))
        if guild is None or guild.id not in self.managed:
            name = guild.name if guild else plan.get("guild")
            await m.reply(
                f"{reply[:1500]}\n\nI can't change {name!r}: it isn't on the managed list.",
                mention_author=False,
            )
            return
        bad = [a for a in actions if any(EMOJI.search(str(v)) for v in a.values())]
        if bad:
            await m.reply(
                f"{reply[:1500]}\n\nRefused: the plan has emoji in {len(bad)} step(s).",
                mention_author=False,
            )
            return
        steps = "\n".join(f"{i}. {self.describe(a)}" for i, a in enumerate(actions, 1))
        body = f"{reply[:900]}\n\nPlan for {guild.name} ({len(actions)} steps):\n{steps}"
        if len(body) > 1950:
            body = body[:1900] + "\n... (more steps)"
        await m.reply(
            body, view=ApproveView(self, Pending(guild.id, actions)), mention_author=False
        )

    def resolve_guild(self, m: discord.Message, name: str | None) -> discord.Guild | None:
        if m.guild:
            return m.guild
        cands = [g for g in self.bot.guilds if g.id in self.managed]
        if name:
            for g in self.bot.guilds:
                if name.lower() in g.name.lower():
                    return g
        return cands[0] if len(cands) == 1 else None

    @staticmethod
    def describe(a: dict) -> str:
        rest = ", ".join(f"{k}={v}" for k, v in a.items() if k != "op")
        return f"{a['op']} ({rest})"

    # ------------------------------------------------------------------ apply

    async def apply(self, p: Pending) -> list[str]:
        g = self.bot.get_guild(p.guild_id)
        if g is None:
            return ["Server not found."]
        out = []
        for i, a in enumerate(p.actions, 1):
            try:
                missing = [k for k in ACTIONS[a["op"]] if not a.get(k)]
                if missing:
                    raise ValueError(f"missing {', '.join(missing)}")
                await getattr(self, "op_" + a["op"])(g, a)
                out.append(f"{i}. ok: {self.describe(a)}")
            except Exception as e:
                out.append(f"{i}. FAILED {a['op']}: {type(e).__name__}: {e}")
            log.info("claude_action", guild_id=g.id, op=a["op"], ok=out[-1].split(":")[0])
        return out

    def chan(self, g: discord.Guild, name: str):
        name = name.lstrip("#").lower()
        c = discord.utils.find(lambda c: c.name.lower() == name, g.channels)
        if c is None:
            raise LookupError(f"no channel {name!r}")
        return c

    def role(self, g: discord.Guild, name: str) -> discord.Role:
        if name.lower() in ("@everyone", "everyone"):
            return g.default_role
        r = discord.utils.find(lambda r: r.name.lower() == name.lower(), g.roles)
        if r is None:
            raise LookupError(f"no role {name!r}")
        return r

    async def member(self, g: discord.Guild, who: str) -> discord.Member:
        if who.isdigit():
            return g.get_member(int(who)) or await g.fetch_member(int(who))
        found = await g.query_members(query=who, limit=1)
        if not found:
            raise LookupError(f"no member {who!r}")
        return found[0]

    def category(self, g: discord.Guild, name: str | None):
        if not name:
            return None
        c = discord.utils.find(lambda c: c.name.lower() == name.lower(), g.categories)
        if c is None:
            raise LookupError(f"no category {name!r}")
        return c

    async def op_create_category(self, g, a):
        await g.create_category(a["name"], reason="Approved Claude plan")

    async def op_create_text_channel(self, g, a):
        ow = {}
        if a.get("private_to_roles"):
            ow[g.default_role] = discord.PermissionOverwrite(view_channel=False)
            for r in a["private_to_roles"]:
                ow[self.role(g, r)] = discord.PermissionOverwrite(view_channel=True)
        await g.create_text_channel(
            a["name"],
            category=self.category(g, a.get("category")),
            topic=a.get("topic"),
            overwrites=ow,
            reason="Approved Claude plan",
        )

    async def op_create_voice_channel(self, g, a):
        await g.create_voice_channel(
            a["name"], category=self.category(g, a.get("category")), reason="Approved Claude plan"
        )

    async def op_edit_channel(self, g, a):
        c = self.chan(g, a["channel"])
        kw = {k: a[k] for k in ("name", "topic", "position") if k in a}
        if "category" in a:
            kw["category"] = self.category(g, a["category"])
        await c.edit(**kw, reason="Approved Claude plan")

    async def op_delete_channel(self, g, a):
        await self.chan(g, a["channel"]).delete(reason="Approved Claude plan")

    def role_kw(self, a) -> dict:
        kw = {}
        if "name" in a:
            kw["name"] = a["name"]
        if a.get("color"):
            kw["colour"] = discord.Colour.from_str(a["color"])
        for k in ("hoist", "mentionable"):
            if k in a:
                kw[k] = bool(a[k])
        if "permissions" in a:
            p = perms_from(a["permissions"])
            if p.administrator:
                raise PermissionError("administrator is never granted by a Claude plan")
            kw["permissions"] = p
        return kw

    async def op_create_role(self, g, a):
        await g.create_role(**self.role_kw(a), reason="Approved Claude plan")

    async def op_edit_role(self, g, a):
        await self.role(g, a["role"]).edit(**self.role_kw(a), reason="Approved Claude plan")

    async def op_delete_role(self, g, a):
        await self.role(g, a["role"]).delete(reason="Approved Claude plan")

    async def op_set_channel_permissions(self, g, a):
        c, t = self.chan(g, a["channel"]), self.role(g, a["target"])
        ow = discord.PermissionOverwrite()
        for n in a.get("allow") or []:
            setattr(ow, n, True)
        for n in a.get("deny") or []:
            setattr(ow, n, False)
        await c.set_permissions(t, overwrite=ow, reason="Approved Claude plan")

    async def op_add_member_role(self, g, a):
        await (await self.member(g, a["member"])).add_roles(
            self.role(g, a["role"]), reason="Approved Claude plan"
        )

    async def op_remove_member_role(self, g, a):
        await (await self.member(g, a["member"])).remove_roles(
            self.role(g, a["role"]), reason="Approved Claude plan"
        )

    async def op_send_message(self, g, a):
        await self.chan(g, a["channel"]).send(a["content"][:2000])


async def setup(bot: commands.Bot):
    await bot.add_cog(ClaudeBridge(bot))
