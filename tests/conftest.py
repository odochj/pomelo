"""Every test session gets its own database, set up as nas-infra's init SQL does.

Roles are cluster-wide, so the ones missing are created here and dropped afterwards.
TEST_DATABASE_URL must be a superuser's.
"""

import os
import re
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from home_api.app import app
from home_api.db import migrate

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://localhost:5432/postgres")

ROLES = {
    "pantry_owner": "NOLOGIN",
    "home_api": "LOGIN",
    "pantry_recipe_writer": "LOGIN",
    "ingestor": "LOGIN",
}

# the schema part of the init SQL
PANTRY_SCHEMA = """
DROP SCHEMA IF EXISTS pantry CASCADE;
CREATE SCHEMA pantry AUTHORIZATION pantry_owner;
GRANT USAGE, CREATE ON SCHEMA pantry TO home_api;
GRANT USAGE ON SCHEMA pantry TO pantry_recipe_writer, ingestor;
"""


def as_role(url: str, role: str) -> str:
    """The same connection, acting as `role` (no password needed)."""
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}options=-c%20role%3D{role}"


@pytest.fixture(scope="session")
def database_url():
    name = f"home_api_test_{uuid.uuid4().hex[:12]}"
    server, query = re.match(r"(postgresql://[^/?]*)[^?]*(.*)", ADMIN_URL).groups()
    database = sql.Identifier(name)
    created = []
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        # one session at a time, so none drops a role another is still using
        admin.execute("SELECT pg_advisory_lock(hashtext('home_api.tests'))")
        try:
            for role, login in ROLES.items():
                if not admin.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname = %s", [role]
                ).fetchone():
                    admin.execute(f"CREATE ROLE {role} {login}")
                    created.append(role)
            admin.execute(sql.SQL("CREATE DATABASE {}").format(database))
            yield f"{server}/{name}{query}"
        finally:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(database)
            )
            for role in reversed(created):
                admin.execute(f"DROP ROLE {role}")


@pytest.fixture
def empty_url(database_url):
    """The session database with an empty schema pantry, as the superuser."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(PANTRY_SCHEMA)
    return database_url


@pytest.fixture
def app_url(empty_url):
    """Migrated by, and connecting as, home_api. The seeded products are removed."""
    url = as_role(empty_url, "home_api")
    migrate(url)
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM pantry.product")
    return url


@pytest.fixture
def client(app_url, monkeypatch):
    monkeypatch.setenv("POSTGRES_URL", app_url)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db(app_url):
    with psycopg.connect(app_url, autocommit=True) as conn:
        yield conn
