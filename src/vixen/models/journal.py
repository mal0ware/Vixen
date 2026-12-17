"""The journal: what happened in the servers Vixen watches (Architect phase 1).

Only servers on the journal list are recorded (JOURNAL_GUILDS, by default the
Claude-managed ones). Message text is kept for JOURNAL_KEEP_DAYS and then
dropped; the counts and server events stay.
"""

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class JournalMessage(Base):
    """One message. `content` becomes None once it is older than the keep window."""

    __tablename__ = "journal_messages"

    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author_bot: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    __table_args__ = (
        Index("ix_journal_messages_guild_time", "guild_id", "created_at"),
        Index("ix_journal_messages_channel_time", "channel_id", "created_at"),
    )


class JournalEvent(Base):
    """A server event: member join/leave, channel or role change, edits, deletes."""

    __tablename__ = "journal_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    subject_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    summary: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    __table_args__ = (Index("ix_journal_events_guild_time", "guild_id", "at"),)


class ServerSnapshot(Base):
    """The server's layout (roles, channels, permissions) at one moment, as JSON."""

    __tablename__ = "server_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (Index("ix_server_snapshots_guild_time", "guild_id", "taken_at"),)
