import os
import re
import shutil
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from pomelo import db as pomelo_db
from pomelo.db import MIGRATIONS, migrate
from tests.conftest import as_role

RECIPE_SQL = Path(
    os.environ.get(
        "POMELO_RECIPES_SQL",
        Path(__file__).parents[2] / "managers/code/sql/pantry-recipes.sql",
    )
)
# used when code-mgr's file is not there (CI)
RECIPE_NAMES = {
    "recipe",
    "recipe_ingredient",
    "recipe_source_url_key",
    "recipe_ingredient_product_idx",
}
PSQL = (
    shutil.which("psql") or "/Applications/Postgres.app/Contents/Versions/17/bin/psql"
)


def add_product(db, name="Oats", unit="g"):
    return db.execute(
        "INSERT INTO pantry.product (name, unit, default_location_id)"
        " VALUES (%s, %s, 1) RETURNING product_id",
        [name, unit],
    ).fetchone()[0]


def move(db, product_id, kind, quantity, location_id=1):
    lot = db.execute(
        "INSERT INTO pantry.stock_lot"
        " (product_id, location_id, stocked_on, date_provenance)"
        " VALUES (%s, %s, current_date, 'none') RETURNING stock_lot_id",
        [product_id, location_id],
    ).fetchone()[0]
    db.execute(
        "INSERT INTO pantry.stock_movement"
        " (stock_lot_id, product_id, location_id, kind, quantity)"
        " VALUES (%s, %s, %s, %s, %s)",
        [lot, product_id, location_id, kind, quantity],
    )


def test_migrations_are_idempotent(empty_url):
    url = as_role(empty_url, "pomelo")
    assert migrate(url) == sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    assert migrate(url) == []
    with psycopg.connect(url) as conn:
        count = conn.execute("SELECT count(*) FROM pantry.location").fetchone()[0]
    assert count == 3


def test_concurrent_migrations_apply_each_file_once(empty_url, monkeypatch, tmp_path):
    url = as_role(empty_url, "pomelo")
    monkeypatch.setattr(pomelo_db, "MIGRATIONS", tmp_path)
    migrate(url)  # the tracking table exists, as on an upgrade
    # slow enough that the two runs overlap; applying it twice raises
    (tmp_path / "001_slow.sql").write_text(
        "SELECT pg_sleep(1); CREATE TABLE pantry.slow (n int);"
    )

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(migrate, [url, url]))

    assert sorted(results) == [[], ["001_slow.sql"]]


def test_missing_schema_is_created(empty_url):
    with psycopg.connect(empty_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA pantry CASCADE")
    migrate(empty_url)  # as the superuser: pomelo may not create schemas
    with psycopg.connect(empty_url) as conn:
        assert conn.execute("SELECT to_regclass('pantry.product')").fetchone()[0]


def test_stock_on_hand_sums_by_product_and_location(db):
    oats, milk = add_product(db), add_product(db, "Milk", "ml")
    move(db, oats, "in", "1000")
    move(db, oats, "consume", "-250.5")
    move(db, oats, "discard", "-49.5")
    move(db, oats, "in", "200", location_id=3)
    move(db, milk, "in", "500")
    move(db, milk, "consume", "-500")

    rows = db.execute("SELECT * FROM pantry.stock_on_hand ORDER BY 1, 2").fetchall()

    assert rows == [(oats, 1, Decimal("700")), (oats, 3, Decimal("200"))]


@pytest.mark.parametrize(
    "kind,quantity", [("in", -1), ("consume", 1), ("discard", 0), ("correct", 0)]
)
def test_movement_sign_is_checked(db, kind, quantity):
    product = add_product(db)
    with pytest.raises(psycopg.errors.CheckViolation):
        move(db, product, kind, quantity)


def test_ingestor_reads_every_relation_and_writes_none(app_url, empty_url):
    with psycopg.connect(empty_url) as conn:
        rows = conn.execute(
            "SELECT c.relname,"
            "       has_table_privilege('ingestor', c.oid, 'SELECT'),"
            "       has_table_privilege('ingestor', c.oid,"
            "                           'INSERT, UPDATE, DELETE, TRUNCATE')"
            "  FROM pg_class c"
            " WHERE c.relnamespace = 'pantry'::regnamespace"
            "   AND c.relkind IN ('r', 'v', 'm', 'p')"
        ).fetchall()
    sessions = [r for r in rows if r[0] == "web_session"]
    rows = [r for r in rows if r[0] != "web_session"]
    assert len(rows) >= 5
    assert [r for r in rows if r[1:] != (True, False)] == []
    assert sessions == [("web_session", False, False)]  # logins are not data


def test_recipe_writer_may_read_and_reference_products_only(app_url, empty_url):
    with psycopg.connect(empty_url) as conn:
        allowed = conn.execute(
            "SELECT has_table_privilege('pantry_recipe_writer', 'pantry.product', p)"
            "  FROM unnest(ARRAY['REFERENCES','SELECT','INSERT','UPDATE','DELETE'])"
            "       WITH ORDINALITY AS t(p, n) ORDER BY n"
        ).fetchall()
    assert [a[0] for a in allowed] == [True, True, False, False, False]


def recipe_names():
    if not RECIPE_SQL.exists():
        return RECIPE_NAMES
    found = re.findall(
        r"CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|VIEW)\s+(?:IF NOT EXISTS\s+)?"
        r"(?:pantry\.)?(\w+)",
        RECIPE_SQL.read_text(),
    )
    return RECIPE_NAMES | set(found)


def test_migrations_create_nothing_named_like_the_recipe_tables(db):
    created = {
        r[0]
        for r in db.execute(
            "SELECT relname FROM pg_class WHERE relnamespace = 'pantry'::regnamespace"
        )
    }
    assert "product" in created
    assert not created & recipe_names()
    assert not [name for name in created if name.startswith("recipe")]


@pytest.mark.skipif(
    not (RECIPE_SQL.exists() and Path(PSQL).exists()),
    reason="needs code-mgr's pantry-recipes.sql and psql",
)
def test_recipe_ddl_applies_on_top_of_the_migrations(app_url, empty_url):
    for _ in range(2):  # it says it is safe to re-run
        subprocess.run(
            [PSQL, "-X", "-q", "-d", empty_url, "-f", str(RECIPE_SQL)],
            check=True,
            capture_output=True,
        )
    title = f"test {uuid.uuid4().hex}"
    insert = "INSERT INTO pantry.recipe (title, origin) VALUES (%s, 'manual')"

    with psycopg.connect(as_role(empty_url, "pantry_recipe_writer")) as conn:
        conn.execute(insert, [title])
    for role in ("pomelo", "ingestor"):
        with psycopg.connect(as_role(empty_url, role)) as conn:
            assert conn.execute("SELECT title FROM pantry.recipe").fetchall()
        with psycopg.connect(as_role(empty_url, role)) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(insert, [title])
    assert migrate(app_url) == []  # a later start is unaffected
