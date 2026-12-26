"""Runtime settings, read from the environment and an optional .env file."""

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from pomelo.oidc import secure_url

SECRET_MIN = 32  # characters of POMELO_SESSION_SECRET


def _list(text: str) -> frozenset[str]:
    return frozenset(part.strip() for part in text.split(",") if part.strip())


def _check_url(value: str, name: str) -> None:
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
            f"{name} must be a valid postgresql:// URL"
            " (percent-encode special characters in the password)"
        ) from None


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
    # the same database as role pantry_recipe_writer, the only one that may write
    # recipes; unset, recipes cannot be added
    RECIPE_WRITER_POSTGRES_URL: SecretStr = SecretStr("")
    # the review queue lists stock dated this many days ahead, or sooner
    EXPIRY_DAYS: int = Field(3, ge=0, le=365)

    # for local development only: no login at all
    AUTH_DISABLED: bool = False
    OIDC_ISSUER: str = ""
    OIDC_CLIENT_ID: str = ""
    OIDC_CLIENT_SECRET: SecretStr = SecretStr("")
    OIDC_REDIRECT_URL: str = ""
    OIDC_SCOPES: str = "openid profile email"
    # comma-separated; all three empty lets in anyone the issuer signs in
    OIDC_ALLOWED_SUBJECTS: str = ""
    OIDC_ALLOWED_EMAILS: str = ""
    OIDC_ALLOWED_GROUPS: str = ""
    SESSION_SECRET: SecretStr = SecretStr("")
    SESSION_HOURS: int = Field(168, ge=1, le=720)

    @model_validator(mode="after")
    def _login_is_configured(self):
        oidc_set = sorted(n for n in self.model_fields_set if n.startswith("OIDC_"))
        if self.AUTH_DISABLED:
            # a deployment with login settings must never come up without a login
            if oidc_set:
                raise ValueError(
                    "POMELO_AUTH_DISABLED=true cannot be combined with "
                    + ", ".join(f"POMELO_{name}" for name in oidc_set)
                )
            return self
        # set but naming nobody must not read as "everybody"
        for name in (n for n in oidc_set if n.startswith("OIDC_ALLOWED_")):
            if not _list(getattr(self, name)):
                raise ValueError(
                    f"POMELO_{name} is set but names nobody; unset it or fill it in"
                )
        needed = (
            "OIDC_ISSUER OIDC_CLIENT_ID OIDC_CLIENT_SECRET OIDC_REDIRECT_URL"
            " SESSION_SECRET"
        ).split()
        missing = [
            f"POMELO_{name}"
            for name in needed
            if not str(getattr(self, name))  # an empty SecretStr is "" too
        ]
        if missing:
            raise ValueError(f"login needs {', '.join(missing)}")
        if len(self.session_secret) < SECRET_MIN:
            raise ValueError(
                f"POMELO_SESSION_SECRET must be at least {SECRET_MIN} characters"
            )
        if not secure_url(self.OIDC_ISSUER):
            raise ValueError("POMELO_OIDC_ISSUER must be https (or http://localhost)")
        redirect = self.OIDC_REDIRECT_URL
        if not (secure_url(redirect) and redirect.endswith("/auth/callback")):
            raise ValueError(
                "POMELO_OIDC_REDIRECT_URL must be https (or http://localhost)"
                " and end /auth/callback"
            )
        return self

    @property
    def auth_disabled(self) -> bool:
        return self.AUTH_DISABLED

    @property
    def session_secret(self) -> str:
        return self.SESSION_SECRET.get_secret_value()

    @property
    def session_seconds(self) -> int:
        return self.SESSION_HOURS * 3600

    @property
    def scopes(self) -> str:
        scopes = self.OIDC_SCOPES.split()
        if "openid" not in scopes:
            scopes.insert(0, "openid")
        if _list(self.OIDC_ALLOWED_GROUPS) and "groups" not in scopes:
            scopes.append("groups")
        return " ".join(scopes)

    @property
    def allowed(self) -> tuple[frozenset, frozenset, frozenset]:
        """Subjects, lower-cased emails and groups."""
        return (
            _list(self.OIDC_ALLOWED_SUBJECTS),
            _list(self.OIDC_ALLOWED_EMAILS.lower()),
            _list(self.OIDC_ALLOWED_GROUPS),
        )

    @field_validator("POSTGRES_URL")
    @classmethod
    def _postgres_url(cls, value: str) -> str:
        _check_url(value, "POMELO_POSTGRES_URL")
        return value

    @field_validator("RECIPE_WRITER_POSTGRES_URL")
    @classmethod
    def _writer_url(cls, value: SecretStr) -> SecretStr:
        if value.get_secret_value():
            _check_url(value.get_secret_value(), "POMELO_RECIPE_WRITER_POSTGRES_URL")
        return value
