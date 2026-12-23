"""Schema migrations: the numbered .sql files, each applied once, in name order.

The recipe tables are not created here, or anywhere in this repo: they come from
code-mgr's pantry-recipes.sql, run by hand after the first start.
"""

from pathlib import Path

import psycopg

MIGRATIONS = Path(__file__).parent / "migrations"


def migrate(url: str) -> list[str]:
    """Apply pending migrations in one transaction and return their names."""
    applied = []
    with psycopg.connect(url, connect_timeout=5) as conn:
        # two processes starting at once must not both apply a file
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('pantry.migrate'))")
        # CREATE SCHEMA IF NOT EXISTS needs CREATE on the database even when the
        # schema is there, and home_api does not have it
        if conn.execute("SELECT to_regnamespace('pantry')").fetchone()[0] is None:
            conn.execute("CREATE SCHEMA IF NOT EXISTS pantry")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS pantry.schema_migration ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM pantry.schema_migration")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name in done:
                continue
            conn.execute(path.read_text())
            conn.execute(
                "INSERT INTO pantry.schema_migration (name) VALUES (%s)", [path.name]
            )
            applied.append(path.name)
    return applied
