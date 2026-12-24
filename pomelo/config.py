"""Runtime settings, read from the environment and an optional .env file."""

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="POMELO_",
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        # the URL holds a password: no error may repeat it
        hide_input_in_errors=True,
    )

    # postgresql://... for role pomelo
    # aliased so that errors name the variable to set
    POSTGRES_URL: str = Field(validation_alias="POMELO_POSTGRES_URL")
    # the review queue lists stock dated this many days ahead, or sooner
    EXPIRY_DAYS: int = Field(3, ge=0, le=365)

    @field_validator("POSTGRES_URL")
    @classmethod
    def _postgres_url(cls, value: str) -> str:
        # libpq quotes what it cannot parse, which may be part of the password, so
        # check here and say nothing about the value
        try:
            if not value.startswith("postgresql://"):
                raise ValueError
            parts = conninfo_to_dict(value)
            # an unescaped / ? or @ in a password spills into these
            if any("@" in parts.get(key, "") for key in ("host", "dbname")):
                raise ValueError
            if not all(p.isdigit() for p in parts.get("port", "").split(",") if p):
                raise ValueError
        except (ValueError, psycopg.Error):
            raise ValueError(
                "POMELO_POSTGRES_URL must be a valid postgresql:// URL"
                " (percent-encode special characters in the password)"
            ) from None
        return value
