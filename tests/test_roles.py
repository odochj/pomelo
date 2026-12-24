"""The test fixtures clean up the cluster roles they make, and only those."""

import uuid

import psycopg
from psycopg import sql

from tests.conftest import MAINTENANCE_URL, create_test_role, drop_test_roles


def test_only_roles_the_tests_made_are_dropped(database_url):
    ours, theirs = (f"pomelo_probe_{uuid.uuid4().hex[:8]}" for _ in range(2))
    with psycopg.connect(MAINTENANCE_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(theirs)))
        try:
            create_test_role(admin, ours, "NOLOGIN")
            create_test_role(admin, theirs, "NOLOGIN")  # exists: not marked

            drop_test_roles(admin, [ours, theirs])

            left = admin.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                [[ours, theirs]],
            ).fetchall()
            assert left == [(theirs,)]
        finally:
            admin.execute(
                sql.SQL("DROP ROLE IF EXISTS {}, {}").format(
                    sql.Identifier(ours), sql.Identifier(theirs)
                )
            )
