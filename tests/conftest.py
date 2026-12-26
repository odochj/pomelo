"""Every test session gets its own database, set up as homelab's init SQL does.

Roles are cluster-wide, so the ones missing are created here, marked as ours and
dropped afterwards. A run that was killed leaves them for the next one to drop.
POMELO_TEST_DATABASE_URL must be a superuser's.
"""

import os
import re
import shutil
import signal
import subprocess
import threading
import uuid
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from pomelo.app import app
from pomelo.db import migrate
from tests.site import Site

ADMIN_URL = os.environ.get(
    "POMELO_TEST_DATABASE_URL", "postgresql://localhost:5432/postgres"
)

ROLES = {
    "pantry_owner": "NOLOGIN",
    "pomelo": "LOGIN",
    "pantry_recipe_writer": "LOGIN",
    "ingestor": "LOGIN",
    "ai_worker": "LOGIN",  # exists on the NAS; here to show it gets nothing
}

# Advisory locks belong to one database, and template1 cannot be copied while
# connected to: the setup always works from `postgres`, whatever the URL names
MAINTENANCE_URL = make_conninfo(ADMIN_URL, dbname="postgres")

TEST_ROLE = "created by the pomelo tests"
# one session at a time, so none drops what another is still using
LOCK = "SELECT pg_advisory_lock(hashtext('pomelo.tests'))"

RECIPE_SQL = Path(
    os.environ.get(
        "POMELO_RECIPES_SQL",
        Path(__file__).parents[2] / "managers/code/sql/pantry-recipes.sql",
    )
)
PSQL = (
    shutil.which("psql") or "/Applications/Postgres.app/Contents/Versions/17/bin/psql"
)
needs_recipe_sql = pytest.mark.skipif(
    not (RECIPE_SQL.exists() and Path(PSQL).exists()),
    reason="needs code-mgr's pantry-recipes.sql and psql",
)


def apply_recipe_sql(url: str) -> None:
    """As run by hand on the NAS, by the superuser."""
    subprocess.run(
        [PSQL, "-X", "-q", "-d", url, "-f", str(RECIPE_SQL)],
        check=True,
        capture_output=True,
    )


# the schema part of the init SQL
PANTRY_SCHEMA = """
DROP SCHEMA IF EXISTS pantry CASCADE;
CREATE SCHEMA pantry AUTHORIZATION pantry_owner;
GRANT USAGE, CREATE ON SCHEMA pantry TO pomelo;
GRANT USAGE ON SCHEMA pantry TO pantry_recipe_writer, ingestor;
"""


def as_role(url: str, role: str) -> str:
    """The same connection, acting as `role` (no password needed)."""
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}options=-c%20role%3D{role}"


def pytest_configure():
    # let `kill` unwind the fixtures, as Ctrl-C does
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)


def create_test_role(admin, role: str, login: str) -> None:
    if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role]).fetchone():
        return
    name = sql.Identifier(role)
    with admin.transaction():  # never a role without its mark
        admin.execute(sql.SQL("CREATE ROLE {} {}").format(name, sql.SQL(login)))
        admin.execute(sql.SQL("COMMENT ON ROLE {} IS {}").format(name, TEST_ROLE))


def drop_test_roles(admin, roles) -> None:
    """Drop those of `roles` that the tests made and nothing depends on. A role
    made by hand has no mark, so it stays."""
    marked = admin.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)"
        " AND shobj_description(oid, 'pg_authid') = %s",
        [list(roles), TEST_ROLE],
    ).fetchall()
    for (role,) in marked:
        try:
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        except psycopg.errors.DependentObjectsStillExist:
            pass  # some database still uses it


def drop_stale_databases(admin) -> None:
    """Test databases left by a killed run. The caller holds LOCK, so no run owns
    them; one with a connection open is left alone."""
    stale = admin.execute(
        "SELECT datname FROM pg_database WHERE datname ~ '^pomelo_test_[0-9a-f]{12}$'"
    ).fetchall()
    for (name,) in stale:
        try:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        except psycopg.errors.ObjectInUse:
            pass


@pytest.fixture(scope="session")
def database_url():
    name = f"pomelo_test_{uuid.uuid4().hex[:12]}"
    server, query = re.match(r"(postgresql://[^/?]*)[^?]*(.*)", ADMIN_URL).groups()
    database = sql.Identifier(name)
    with psycopg.connect(MAINTENANCE_URL, autocommit=True) as admin:
        admin.execute(LOCK)
        drop_stale_databases(admin)
        drop_test_roles(admin, ROLES)
        try:
            for role, login in ROLES.items():
                create_test_role(admin, role, login)
            admin.execute(sql.SQL("CREATE DATABASE {}").format(database))
            yield f"{server}/{name}{query}"
        finally:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(database)
            )
            drop_test_roles(admin, ROLES)


@pytest.fixture
def empty_url(database_url):
    """The session database with an empty schema pantry, as the superuser."""
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(PANTRY_SCHEMA)
    return database_url


@pytest.fixture
def app_url(empty_url):
    """Migrated by, and connecting as, pomelo. The seeded products are removed."""
    url = as_role(empty_url, "pomelo")
    migrate(url)
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM pantry.product")
    return url


@pytest.fixture
def client(app_url, monkeypatch):
    """Login is off here (tests/test_auth.py covers it); CSRF still applies."""
    monkeypatch.setenv("POMELO_POSTGRES_URL", app_url)
    monkeypatch.setenv("POMELO_AUTH_DISABLED", "true")
    with TestClient(app) as test_client:
        test_client.headers["X-CSRF-Token"] = app.state.dev_csrf
        yield test_client


@pytest.fixture
def db(app_url):
    with psycopg.connect(app_url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def site():
    found = Site()
    thread = threading.Thread(target=found.server.serve_forever, daemon=True)
    thread.start()
    yield found
    found.server.shutdown()
    found.server.server_close()
