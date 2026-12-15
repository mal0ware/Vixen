"""The new cogs load, register their slash commands, and every command is valid for Discord."""

import sys
from pathlib import Path

import discord
from discord.ext import commands

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

COGS = ["cogs.community", "cogs.roles", "cogs.claude_bridge", "cogs.help_cog"]


def walk(cmd):
    yield cmd
    for sub in getattr(cmd, "commands", []):
        yield from walk(sub)


async def test_cogs_register_valid_commands():
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none(), help_command=None)
    for ext in COGS:
        await bot.load_extension(ext)
    try:
        top = {c.name for c in bot.tree.get_commands()}
        assert {"setup", "automod", "warn", "cases", "levels", "ticket", "schedule"} <= top
        assert {"colors", "embed"} <= top
        assert len(top) == len(bot.tree.get_commands())  # no duplicate names
        for cmd in bot.tree.get_commands():
            payload = cmd.to_dict(bot.tree)  # raises on invalid names or options
            assert len(payload["description"]) <= 100
            for c in walk(cmd):
                assert c.name == c.name.lower() and len(c.name) <= 32
                assert 1 <= len(c.description) <= 100
    finally:
        for ext in COGS:
            await bot.unload_extension(ext)
