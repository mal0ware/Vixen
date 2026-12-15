"""add community tables: guild_config, mod_cases, member_xp, level_rewards, tickets, scheduled_posts

Revision ID: c0ff1ce5a001
Revises: 04643059de59
Create Date: 2026-12-15 06:00:00+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c0ff1ce5a001"
down_revision: str | None = "04643059de59"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _ts() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "guild_config",
        sa.Column("guild_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("modlog_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("welcome_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("welcome_text", sa.String(length=1500), nullable=True),
        sa.Column("autorole_id", sa.BigInteger(), nullable=True),
        sa.Column("automod_enabled", sa.Boolean(), nullable=False),
        sa.Column("block_links", sa.Boolean(), nullable=False),
        sa.Column("levels_enabled", sa.Boolean(), nullable=False),
        sa.Column("levelup_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("stack_rewards", sa.Boolean(), nullable=False),
        sa.Column("ticket_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("ticket_staff_role_id", sa.BigInteger(), nullable=True),
        *_ts(),
        sa.PrimaryKeyConstraint("guild_id"),
    )
    op.create_table(
        "mod_cases",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("case_no", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=20), nullable=False),
        sa.Column("target_id", sa.BigInteger(), nullable=False),
        sa.Column("moderator_id", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(length=1000), nullable=True),
        *_ts(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("guild_id", "case_no", name="uq_mod_cases_guild_case"),
    )
    op.create_index("ix_mod_cases_guild_id", "mod_cases", ["guild_id"])
    op.create_index("ix_mod_cases_target_id", "mod_cases", ["target_id"])
    op.create_table(
        "member_xp",
        sa.Column("guild_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("xp", sa.Integer(), nullable=False),
        sa.Column("level", sa.Integer(), nullable=False),
        sa.Column("messages", sa.Integer(), nullable=False),
        sa.Column("last_award_at", sa.DateTime(timezone=True), nullable=True),
        *_ts(),
        sa.PrimaryKeyConstraint("guild_id", "user_id"),
    )
    op.create_index("ix_member_xp_guild_xp", "member_xp", ["guild_id", "xp"])
    op.create_table(
        "level_rewards",
        sa.Column("guild_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("level", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("role_id", sa.BigInteger(), nullable=False),
        *_ts(),
        sa.PrimaryKeyConstraint("guild_id", "level"),
    )
    op.create_table(
        "tickets",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("thread_id", sa.BigInteger(), nullable=True),
        sa.Column("opener_id", sa.BigInteger(), nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=True),
        sa.Column("open", sa.Boolean(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_by", sa.BigInteger(), nullable=True),
        *_ts(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("guild_id", "number", name="uq_tickets_guild_number"),
        sa.UniqueConstraint("thread_id"),
    )
    op.create_index("ix_tickets_guild_id", "tickets", ["guild_id"])
    op.create_index("ix_tickets_opener_id", "tickets", ["opener_id"])
    op.create_table(
        "scheduled_posts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("design", sa.String(length=100), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("repeat_minutes", sa.Integer(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("skipped_runs", sa.Integer(), nullable=False),
        *_ts(),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_scheduled_posts_guild_id", "scheduled_posts", ["guild_id"])
    op.create_index("ix_scheduled_posts_due", "scheduled_posts", ["enabled", "due_at"])


def downgrade() -> None:
    op.drop_index("ix_scheduled_posts_due", table_name="scheduled_posts")
    op.drop_index("ix_scheduled_posts_guild_id", table_name="scheduled_posts")
    op.drop_table("scheduled_posts")
    op.drop_index("ix_tickets_opener_id", table_name="tickets")
    op.drop_index("ix_tickets_guild_id", table_name="tickets")
    op.drop_table("tickets")
    op.drop_table("level_rewards")
    op.drop_index("ix_member_xp_guild_xp", table_name="member_xp")
    op.drop_table("member_xp")
    op.drop_index("ix_mod_cases_target_id", table_name="mod_cases")
    op.drop_index("ix_mod_cases_guild_id", table_name="mod_cases")
    op.drop_table("mod_cases")
    op.drop_table("guild_config")
