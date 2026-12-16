"""/remind cog.

Three subcommands:
    /remind set <duration> <message>   schedule a future DM
    /remind list                       your unfired reminders
    /remind cancel <id>                cancel one of your reminders

Background poller

A `discord.ext.tasks.loop` runs every 30 s. Each tick:
    1. Query unfired reminders with `due_at <= now`.
    2. DM each user, one reminder at a time.
    3. Mark it fired in its own committed session: when delivered, when it
       can never be delivered (DMs closed, user gone), or when it is still
       failing 24 h after it was due. Other failures retry next tick.
       See `_poll` for details.

Worst-case lag from due time to DM is ~30 s (one full loop interval).
Acceptable for a personal reminders bot — if you need second-precision,
swap the polling for a sleep-until-next-due cursor pattern.
"""

from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vixen.db import get_session
from vixen.logging import get_logger
from vixen.models import Reminder
from vixen.services import reminders

log = get_logger(__name__)

# A reminder that still can't be sent this long after it was due is marked
# fired anyway, so a lasting fault can't keep it retrying forever.
GIVE_UP_AFTER = timedelta(hours=24)

# Discord's message limit.
_MAX_REPLY = 2000
# Reminder ids are Postgres INTEGER; a bigger number from the slash option
# failed in the database instead of reading as "no such reminder".
_MAX_REMINDER_ID = 2**31 - 1


def _overdue(reminder: Reminder, now: datetime) -> timedelta:
    due_at = reminder.due_at
    if due_at.tzinfo is None:  # SQLite hands back naive UTC
        due_at = due_at.replace(tzinfo=UTC)
    return now - due_at


def format_reminder_list(rows: list[Reminder]) -> str:
    """One line per reminder, kept under Discord's 2000-character limit.

    Each reminder can hold 500 characters, so a handful of long ones used
    to make the reply too long to send. Long texts are shortened, and
    once the reply is full the rest are counted instead of listed.
    """
    lines: list[str] = []
    used = 0
    for i, r in enumerate(rows):
        text = r.message if len(r.message) <= 80 else r.message[:79] + "…"
        line = f"**{r.id}.** <t:{int(r.due_at.timestamp())}:R> — {text}"
        more = f"…and {len(rows) - i} more."
        if used + len(line) + 1 + len(more) > _MAX_REPLY:
            lines.append(more)
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


class RemindersCog(commands.Cog):
    """Schedule DM reminders to yourself."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Start the polling loop. Cancellation happens in cog_unload below.
        self._poll.start()

    # discord.py accepts a sync cog_unload (|maybecoro|); its stub types it async.
    def cog_unload(self) -> None:  # type: ignore[override]
        self._poll.cancel()

    # ---------------------------------------------------------------- #
    # Background poller
    # ---------------------------------------------------------------- #

    @tasks.loop(seconds=30)
    async def _poll(self) -> None:
        """Send every reminder whose time has come.

        Each reminder is handled on its own: the DM, then `mark_fired` in
        its own short session, committed at once. A failure on one reminder
        therefore never rolls back the ones already sent this tick (which
        would send them again 30 s later).

        - Delivered, or undeliverable for good (DMs closed, user gone):
          marked fired.
        - Any other error (Discord 5xx or 429, network, timeouts): left
          unfired and retried next tick, until it is GIVE_UP_AFTER overdue;
          then marked fired so a lasting fault can't retry forever.
        - If marking fails after the DM went out, the DM can go out once
          more next tick. That is logged.
        """
        try:
            async with get_session() as session:
                due = await reminders.due(session)
        except Exception:
            # Never let the polling loop die; the next tick tries again.
            log.exception("reminder_poll_failed")
            return

        now = datetime.now(UTC)
        for reminder in due:
            done = await self._deliver(reminder)
            if not done and _overdue(reminder, now) < GIVE_UP_AFTER:
                continue
            if not done:
                log.warning("reminder_given_up", reminder_id=reminder.id)
            try:
                async with get_session() as session:
                    await reminders.mark_fired(session, reminder.id)
            except Exception:
                log.exception("reminder_mark_fired_failed", reminder_id=reminder.id)

    async def _deliver(self, reminder: Reminder) -> bool:
        """DM one reminder. True when finished with it, False to retry later."""
        try:
            # get_user only sees cached users; fetch the rest rather than
            # dropping their reminder unsent.
            user = self.bot.get_user(reminder.user_discord_id) or await self.bot.fetch_user(
                reminder.user_discord_id
            )
            await user.send(f"⏰ Reminder: {reminder.message}")
        except (discord.Forbidden, discord.NotFound):
            # DMs closed or the user is gone: retrying can't help.
            log.info(
                "reminder_dm_undeliverable",
                user_id=reminder.user_discord_id,
                reminder_id=reminder.id,
            )
        except Exception:
            # Discord 5xx/429, network errors, timeouts: try next tick.
            log.warning(
                "reminder_dm_retry",
                user_id=reminder.user_discord_id,
                reminder_id=reminder.id,
                exc_info=True,
            )
            return False
        return True

    @_poll.before_loop
    async def _wait_until_ready(self) -> None:
        # Don't start polling until the bot is logged in. Otherwise
        # `bot.get_user` returns None for everyone.
        await self.bot.wait_until_ready()

    # ---------------------------------------------------------------- #
    # /remind set
    # ---------------------------------------------------------------- #

    remind_group = app_commands.Group(
        name="remind",
        description="Schedule reminders.",
    )

    @remind_group.command(name="set", description="Set a reminder.")
    @app_commands.describe(
        duration="When to remind, e.g. '5m', '1h30m', '2d'.",
        message="What to remind you about.",
    )
    async def set_cmd(
        self,
        interaction: discord.Interaction,
        duration: str,
        message: str,
    ) -> None:
        try:
            seconds = reminders.parse_duration(duration)
        except ValueError as e:
            await interaction.response.send_message(f"Couldn't parse duration: {e}", ephemeral=True)
            return

        try:
            async with get_session() as session:
                reminder = await reminders.create(session, interaction.user.id, message, seconds)
        except ValueError as e:
            await interaction.response.send_message(str(e).capitalize() + ".", ephemeral=True)
            return

        # Render the due time as Discord's <t:UNIX:R> so the user sees a
        # relative time their client localizes ("in 30 minutes").
        await interaction.response.send_message(
            f"OK — reminding you <t:{int(reminder.due_at.timestamp())}:R>: _{message}_",
            ephemeral=True,
        )

    # ---------------------------------------------------------------- #
    # /remind list
    # ---------------------------------------------------------------- #

    @remind_group.command(name="list", description="Show your pending reminders.")
    async def list_cmd(self, interaction: discord.Interaction) -> None:
        async with get_session() as session:
            rows = await reminders.list_for_user(session, interaction.user.id)

        if not rows:
            await interaction.response.send_message("No pending reminders.", ephemeral=True)
            return

        await interaction.response.send_message(format_reminder_list(rows), ephemeral=True)

    # ---------------------------------------------------------------- #
    # /remind cancel
    # ---------------------------------------------------------------- #

    @remind_group.command(name="cancel", description="Cancel a pending reminder.")
    @app_commands.describe(reminder_id="ID from /remind list.")
    async def cancel_cmd(
        self,
        interaction: discord.Interaction,
        reminder_id: app_commands.Range[int, 1, _MAX_REMINDER_ID],
    ) -> None:
        async with get_session() as session:
            removed = await reminders.cancel(session, reminder_id, interaction.user.id)

        if removed:
            await interaction.response.send_message(
                f"Cancelled reminder #{reminder_id}.", ephemeral=True
            )
        else:
            # Either the id doesn't exist or it belongs to someone else.
            # Same response either way — don't leak whether other users'
            # reminders exist.
            await interaction.response.send_message(
                f"No reminder #{reminder_id} in your list.", ephemeral=True
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RemindersCog(bot))
