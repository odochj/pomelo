"""Runtime settings, read from the environment and an optional .env file."""

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    # postgresql://... for role home_api
    POSTGRES_URL: str
    # the review queue lists stock dated this many days ahead, or sooner
    EXPIRY_DAYS: int = Field(3, ge=0, le=365)

    @field_validator("POSTGRES_URL")
    @classmethod
    def _postgres_url(cls, value: str) -> str:
        if not value.startswith("postgresql://"):
            raise ValueError("POSTGRES_URL must be a postgresql:// URL")
        return value
