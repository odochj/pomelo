"""Runtime settings, read from the environment and an optional .env file."""

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    # postgresql://... for role home_api
    POSTGRES_URL: str

    @field_validator("POSTGRES_URL")
    @classmethod
    def _postgres_url(cls, value: str) -> str:
        if not value.startswith("postgresql://"):
            raise ValueError("POSTGRES_URL must be a postgresql:// URL")
        return value
