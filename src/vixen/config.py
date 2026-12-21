"""Typed application config loaded from environment variables.

We use pydantic-settings so every config value is:

- Read from the environment (or .env at startup).
- Validated for type at startup. If DISCORD_TOKEN is missing or GUILD_ID
  isn't an integer, the bot fails immediately on boot rather than crashing
  mid-command somewhere far from the cause.
- Cached by `get_settings()` so we parse the env exactly once.
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Discord ---
    # Defaults are deliberate placeholders so utility commands (alembic, ipython,
    # tests) can construct Settings without a real token. The actual bot startup
    # path validates these in `bot.main()` and refuses to launch with placeholders.
    discord_token: str = Field("", description="Bot token from Discord Developer Portal")
    guild_id: int = Field(0, description="Primary dev guild for fast slash-command sync")

    # --- Database / cache ---
    # Non-default host ports (5433 / 6380) — see docker-compose.yml for why.
    database_url: str = Field(
        "postgresql+asyncpg://vixen:vixen@localhost:5433/vixen",
        description="Async SQLAlchemy URL for Postgres",
    )
    redis_url: str = Field(
        "redis://localhost:6380/0",
        description="Redis URL (db 0 by default)",
    )

    # --- Claude bridge (cogs/claude_bridge.py) ---
    # Only this user ID can reach Claude through Vixen. 0 means nobody.
    owner_user_id: int = Field(0, description="Discord user ID of the bot's owner")
    claude_managed_guilds: str = Field(
        "", description="Comma-separated server IDs plans may change"
    )
    claude_bridge: str = Field("on", description="on | off")
    claude_workdir: str = Field("", description="Folder the headless Claude call runs in")
    # Remembers `claude off` across restarts. Empty means data/claude_bridge.json.
    claude_state_file: str = Field("", description="Where the on/off switch is saved")

    # --- Journal (cogs/journal.py): Architect phase 1, read-only ---
    # Servers to record. Empty means the Claude-managed servers. Others are never recorded.
    journal_guilds: str = Field("", description="Comma-separated server IDs to journal")
    journal_keep_days: int = Field(30, description="Days message text is kept")
    # Off by default: the reports use counts only, so message text isn't needed.
    journal_keep_text: bool = Field(False, description="Store message text in the journal")
    journal_retain_days: int = Field(90, description="Days message rows and events are kept")

    # --- /summary (cogs/summary.py): owner-only channel summaries saved to Alexandria ---
    # Empty means ~/Github Stuff/alexandria.
    alexandria_dir: str = Field("", description="Alexandria git repo the summaries go to")
    # /archive: a whole channel. The raw history is cached here, outside git (it holds
    # other people's messages). Empty means data/archives in the Vixen folder.
    archive_dir: str = Field("", description="Local cache for /archive")
    # Months go to the cheaper model; years and the whole channel to the better one.
    archive_model: str = Field("haiku", description="Claude model for /archive months")
    archive_rollup_model: str = Field("sonnet", description="Claude model for /archive roll-ups")

    # --- Local chat for everyone else (services/local_chat.py). Off by default. ---
    local_chat: str = Field("off", description="on | off")
    # The normal (not abliterated) model: in the 2026-12-15 persona test it held every line
    # (no slurs, no going after a third person, no drug help) where the uncensored build
    # broke several. Strangers reach this chat.
    local_chat_model: str = Field("qwen3.5:9b", description="Ollama model")
    ollama_url: str = Field("http://127.0.0.1:11434", description="Ollama server")

    # --- Runtime ---
    env: str = Field("dev", description="dev | prod")
    log_level: str = Field("INFO")


@lru_cache
def get_settings() -> Settings:
    """Lazy singleton: first caller pays parse cost, all callers cached."""
    return Settings()  # type: ignore[call-arg]  # required fields supplied by env
