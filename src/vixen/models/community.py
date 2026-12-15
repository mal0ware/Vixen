"""Community features: server settings, moderation cases, XP, tickets, scheduled posts.

All rows are keyed by Discord server ID, so one Vixen can serve several servers.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin


class GuildConfig(Base, TimestampMixin):
    """Per-server settings for the community features. Missing row = everything off."""

    __tablename__ = "guild_config"

    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    modlog_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    welcome_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    welcome_text: Mapped[str | None] = mapped_column(String(1500), nullable=True)
    autorole_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    automod_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    block_links: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    levels_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    levelup_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    stack_rewards: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    ticket_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ticket_staff_role_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class ModCase(Base, TimestampMixin):
    """One moderation action. `case_no` counts up per server: Case 1, Case 2, ..."""

    __tablename__ = "mod_cases"
    __table_args__ = (UniqueConstraint("guild_id", "case_no", name="uq_mod_cases_guild_case"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    case_no: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    target_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    moderator_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(1000), nullable=True)


class MemberXP(Base, TimestampMixin):
    __tablename__ = "member_xp"
    __table_args__ = (Index("ix_member_xp_guild_xp", "guild_id", "xp"),)

    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    xp: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    level: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    messages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_award_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LevelReward(Base, TimestampMixin):
    __tablename__ = "level_rewards"

    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    level: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    role_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


class Ticket(Base, TimestampMixin):
    __tablename__ = "tickets"
    __table_args__ = (UniqueConstraint("guild_id", "number", name="uq_tickets_guild_number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    thread_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, nullable=True)
    opener_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    subject: Mapped[str | None] = mapped_column(String(200), nullable=True)
    open: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class ScheduledPost(Base, TimestampMixin):
    """A message or embed design posted at `due_at`, once or every `repeat_minutes`."""

    __tablename__ = "scheduled_posts"
    __table_args__ = (Index("ix_scheduled_posts_due", "enabled", "due_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    design: Mapped[str | None] = mapped_column(String(100), nullable=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    repeat_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    skipped_runs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
