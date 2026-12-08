"""Application settings loaded from the backend .env file."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Settings shared by the API and database migrations."""

    DATABASE_URL: str
    PENDING_SYNC_MIN_AGE_SECONDS: int = 60
    # Real secrets must come from .env and must never be committed.
    WEBHOOK_SECRET: str = "whsec_dev_only_change_me"
    WEBHOOK_TOLERANCE_SECONDS: int = 300

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """Return one cached settings object for the process."""
    return Settings()
