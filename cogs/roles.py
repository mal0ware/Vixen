"""Colour-role picker and pre-designed embeds.

- Button presses on a colour picker (custom_id `vixen:color:...`) are handled
  here, so the picker keeps working after any restart: the role ID is inside
  the button's custom_id and nothing else is stored.
- `/colors setup` (Manage Roles) creates the palette's roles if missing and
  posts the picker in a channel.
- `/embed post` (Manage Server) posts a design from `data/embeds/`.

While Vixen is offline the buttons answer "This interaction failed". The
hosting plan in docs/ covers keeping it online.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from vixen.logging import get_logger
from vixen.services import color_roles as cr
from vixen.services.embeds import EmbedDesignError, design_names, load_design, to_embed

log = get_logger(__name__)

EMBED_DIR = Path(__file__).resolve().parents[1] / "data" / "embeds"


class ColourButton(discord.ui.Button):
    def __init__(self, custom_id: str, label: str, style: discord.ButtonStyle):
        super().__init__(custom_id=custom_id, label=label, style=style)


def picker_view(roles: list[tuple[int, str]]) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for row in cr.button_rows(roles):
        for b in row["components"]:
            style = discord.ButtonStyle(b["style"])
            view.add_item(ColourButton(b["custom_id"], b["label"], style))
    return view


def picker_embed(roles: list[tuple[int, str]]) -> discord.Embed:
    e = discord.Embed(
        title="Name colour",
        description="Pick a colour for your name. Pick it again, or press Clear, to remove it.\n\n"
        + cr.swatch_lines(roles),
        colour=0x58A6FF,
    )
    e.set_footer(text="One colour at a time. Changes apply instantly.")
    return e


class RolesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # -------------------------------------------------------------- buttons

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type is not discord.InteractionType.component:
            return
        data = cast(dict[str, Any], interaction.data or {})
        custom_id = str(data.get("custom_id", ""))
        chosen = cr.parse_custom_id(custom_id)
        if chosen is None or interaction.guild is None:
            return
        member = interaction.user
        if not isinstance(member, discord.Member):
            return
        # Only cosmetic roles count: a "Color: ..." role that grants permissions is ignored.
        colour_roles = [
            r
            for r in interaction.guild.roles
            if cr.is_colour_role(r.name) and r.permissions.value == 0
        ]
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            add, remove = cr.plan_change(
                [r.id for r in member.roles], [r.id for r in colour_roles], chosen
            )
        except ValueError:
            await interaction.followup.send(
                "That colour no longer exists. Ask a moderator to refresh the picker.",
                ephemeral=True,
            )
            return
        by_id = {r.id: r for r in colour_roles}
        try:
            if remove:
                await member.remove_roles(*(by_id[i] for i in remove), reason="Colour picker")
            if add:
                await member.add_roles(*(by_id[i] for i in add), reason="Colour picker")
        except discord.Forbidden:
            await interaction.followup.send(
                "I can't change that role. My role has to be above the colour roles.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            log.exception("colour_role_change_failed")
            await interaction.followup.send(
                "Discord refused the change. Try again.", ephemeral=True
            )
            return
        if add:
            msg = f"Your name colour is now {by_id[next(iter(add))].name[len(cr.ROLE_PREFIX) :]}."
        else:
            msg = "Your name colour is cleared."
        await interaction.followup.send(msg, ephemeral=True)

    # -------------------------------------------------------------- commands

    colors = app_commands.Group(name="colors", description="Colour roles")

    @colors.command(name="setup", description="Create the colour roles and post the picker")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def colors_setup(self, interaction: discord.Interaction, channel: discord.TextChannel):
        guild = interaction.guild
        assert guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        existing = {r.name: r for r in guild.roles}
        roles: list[tuple[int, str]] = []
        for c in cr.PALETTE:
            role = existing.get(c.name) or await guild.create_role(
                name=c.name, colour=discord.Colour(c.value), reason="Colour picker setup"
            )
            roles.append((role.id, c.label))
        await channel.send(embed=picker_embed(roles), view=picker_view(roles))
        await interaction.followup.send(f"Picker posted in {channel.mention}.", ephemeral=True)

    embed = app_commands.Group(name="embed", description="Pre-designed embeds")

    @embed.command(name="post", description="Post a pre-designed embed")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def embed_post(
        self, interaction: discord.Interaction, name: str, channel: discord.TextChannel
    ):
        path = EMBED_DIR / f"{name}.json"
        if name not in design_names(EMBED_DIR):  # also blocks paths outside data/embeds
            await interaction.response.send_message(f"No design named {name!r}.", ephemeral=True)
            return
        try:
            design = load_design(path)
        except EmbedDesignError as e:
            await interaction.response.send_message(f"Design error: {e}", ephemeral=True)
            return
        await channel.send(embed=to_embed(design))
        await interaction.response.send_message(f"Posted in {channel.mention}.", ephemeral=True)

    @embed_post.autocomplete("name")
    async def _names(self, interaction: discord.Interaction, current: str):
        return [
            app_commands.Choice(name=n, value=n)
            for n in design_names(EMBED_DIR)
            if current.lower() in n.lower()
        ][:25]

    async def cog_app_command_error(self, interaction: discord.Interaction, error):
        if isinstance(error, app_commands.MissingPermissions):
            text = "You need " + ", ".join(error.missing_permissions) + " for that."
        else:
            log.exception("roles_command_failed", error=repr(error))
            text = f"That failed: {type(error).__name__}."
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(RolesCog(bot))
