"""Schema migrations: the numbered .sql files, each applied once, in name order.

The recipe tables are not created here, or anywhere in this repo: they come from
code-mgr's pantry-recipes.sql, run by hand after the first start.
"""

import logging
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
        # schema is there, and pomelo does not have it
        if conn.execute("SELECT to_regnamespace('pantry')").fetchone()[0] is None:
            conn.execute("CREATE SCHEMA IF NOT EXISTS pantry")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS pantry.schema_migration ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM pantry.schema_migration")}

        def apply(paths, prefix=""):
            for path in sorted(paths):
                name = prefix + path.name
                if name in done:
                    continue
                conn.execute(path.read_text())
                conn.execute(
                    "INSERT INTO pantry.schema_migration (name) VALUES (%s)", [name]
                )
                applied.append(name)

        apply(MIGRATIONS.glob("*.sql"))
        # what builds on the recipe tables waits until they have been made
        if conn.execute(
            "SELECT to_regclass('pantry.recipe') IS NOT NULL"
            "   AND to_regclass('pantry.recipe_ingredient') IS NOT NULL"
        ).fetchone()[0]:
            before = len(applied)
            try:
                with conn.transaction():  # a savepoint: the rest still commits
                    apply(
                        (MIGRATIONS / "after_recipes").glob("*.sql"), "after_recipes/"
                    )
            except psycopg.Error:
                del applied[before:]
                logging.getLogger("pomelo").exception(
                    "The recipe pages are off: their migration failed"
                )
    return applied
