"""Application settings loaded from the backend .env file."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_WEBHOOK_SECRET = "whsec_dev_only_change_me"


class Settings(BaseSettings):
    """Settings shared by the API and database migrations."""

    DATABASE_URL: str
    ENVIRONMENT: Literal["development", "test", "production"] = "development"
    PENDING_SYNC_MIN_AGE_SECONDS: int = 60
    # Real secrets must come from .env and must never be committed.
    WEBHOOK_SECRET: str = DEFAULT_WEBHOOK_SECRET
    WEBHOOK_TOLERANCE_SECONDS: int = 300

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def require_production_webhook_secret(self) -> "Settings":
        """Reject the development webhook secret in production."""
        if self.ENVIRONMENT == "production" and (
            self.WEBHOOK_SECRET == DEFAULT_WEBHOOK_SECRET
            or len(self.WEBHOOK_SECRET) < 32
        ):
            raise ValueError(
                "Production WEBHOOK_SECRET must be custom and at least 32 characters"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return one cached settings object for the process."""
    return Settings()
