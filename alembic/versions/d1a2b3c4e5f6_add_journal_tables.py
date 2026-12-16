"""add journal tables: journal_messages, journal_events, server_snapshots

Revision ID: d1a2b3c4e5f6
Revises: c0ff1ce5a001
Create Date: 2026-12-17 04:00:00+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d1a2b3c4e5f6"
down_revision: str | None = "c0ff1ce5a001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "journal_messages",
        sa.Column("message_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("author_id", sa.BigInteger(), nullable=False),
        sa.Column("author_bot", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("message_id"),
    )
    op.create_index(
        "ix_journal_messages_guild_time", "journal_messages", ["guild_id", "created_at"]
    )
    op.create_index(
        "ix_journal_messages_channel_time", "journal_messages", ["channel_id", "created_at"]
    )
    op.create_table(
        "journal_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("subject_id", sa.BigInteger(), nullable=True),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_journal_events_guild_time", "journal_events", ["guild_id", "at"])
    op.create_table(
        "server_snapshots",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_server_snapshots_guild_time", "server_snapshots", ["guild_id", "taken_at"])


def downgrade() -> None:
    op.drop_index("ix_server_snapshots_guild_time", table_name="server_snapshots")
    op.drop_table("server_snapshots")
    op.drop_index("ix_journal_events_guild_time", table_name="journal_events")
    op.drop_table("journal_events")
    op.drop_index("ix_journal_messages_channel_time", table_name="journal_messages")
    op.drop_index("ix_journal_messages_guild_time", table_name="journal_messages")
    op.drop_table("journal_messages")
