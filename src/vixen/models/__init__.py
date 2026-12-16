"""ORM models. Importing this package registers every table on Base.metadata
so Alembic can autogenerate migrations against the full schema.
"""

from .base import Base, TimestampMixin
from .community import GuildConfig, LevelReward, MemberXP, ModCase, ScheduledPost, Ticket
from .guild import Guild
from .inventory import InventoryItem
from .journal import JournalEvent, JournalMessage, ServerSnapshot
from .lottery import LotteryEntry
from .reminder import Reminder
from .snipe import SnipeScore
from .transaction import Transaction
from .user import User

__all__ = [
    "Base",
    "Guild",
    "GuildConfig",
    "InventoryItem",
    "JournalEvent",
    "JournalMessage",
    "LevelReward",
    "LotteryEntry",
    "MemberXP",
    "ModCase",
    "Reminder",
    "ScheduledPost",
    "ServerSnapshot",
    "SnipeScore",
    "Ticket",
    "TimestampMixin",
    "Transaction",
    "User",
]
