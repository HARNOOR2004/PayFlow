"""Tests for production-only settings validation."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def make_settings(environment: str, secret: str | None = None) -> Settings:
    """Build settings without consulting the cached process settings."""
    values: dict[str, object] = {
        "DATABASE_URL": "postgresql+psycopg://payflow:example@localhost/payflow",
        "ENVIRONMENT": environment,
        "_env_file": None,
    }
    if secret is not None:
        values["WEBHOOK_SECRET"] = secret
    return Settings(**values)


def test_production_rejects_default_webhook_secret() -> None:
    with pytest.raises(ValidationError, match="Production WEBHOOK_SECRET"):
        make_settings("production", "whsec_dev_only_change_me")


def test_production_rejects_short_webhook_secret() -> None:
    with pytest.raises(ValidationError, match="Production WEBHOOK_SECRET"):
        make_settings("production", "short-secret")


def test_production_accepts_long_custom_webhook_secret() -> None:
    settings = make_settings("production", "a" * 32)

    assert settings.ENVIRONMENT == "production"


def test_development_accepts_default_webhook_secret() -> None:
    settings = make_settings("development", "whsec_dev_only_change_me")

    assert settings.WEBHOOK_SECRET == "whsec_dev_only_change_me"
