import shutil

import psycopg
import pytest

from home_api import db as home_db
from home_api.db import MIGRATIONS, migrate
from tests.conftest import as_role

MEAT = {"poultry", "minced_meat", "meat_cuts", "sausages", "cooked_meat"}
BREAD_FRUIT_VEG = {
    "bread",
    "leafy_greens",
    "root_veg",
    "tender_veg",
    "firm_veg",
    "mushrooms",
    "apples",
    "citrus",
    "berries",
}


def test_every_seeded_product_has_a_sourced_shelf_life_where_it_lives(empty_url):
    migrate(as_role(empty_url, "home_api"))
    with psycopg.connect(empty_url) as conn:
        total, covered = conn.execute(
            "SELECT count(*), count(s.days)"
            "  FROM pantry.product p"
            "  JOIN pantry.location l ON l.location_id = p.default_location_id"
            "  LEFT JOIN pantry.shelf_life s"
            "    ON s.food_category = p.food_category AND s.location_kind = l.kind"
        ).fetchone()
        sources = conn.execute("SELECT source FROM pantry.shelf_life").fetchall()
    assert 50 <= total == covered
    assert all("https://" in source for (source,) in sources)


def test_safety_critical_shelf_lives(empty_url):
    migrate(as_role(empty_url, "home_api"))
    with psycopg.connect(empty_url) as conn:
        days = {
            (category, kind): n
            for category, kind, n in conn.execute(
                "SELECT food_category, location_kind, days FROM pantry.shelf_life"
            )
        }
    fridge = ("poultry", "minced_meat", "fish", "milk", "cooked_meat")
    assert [days[c, "fridge"] for c in fridge] == [1, 1, 1, 5, 2]
    for categories, limit in ((MEAT, 60), (BREAD_FRUIT_VEG, 90)):
        frozen = {c: days[c, "freezer"] for c in categories if (c, "freezer") in days}
        assert frozen and max(frozen.values()) <= limit, frozen


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO pantry.shelf_life VALUES (' ', 'fridge', 1, 'x')",
        "UPDATE pantry.product SET food_category = ''",
    ],
)
def test_blank_food_category_is_refused(empty_url, statement):
    url = as_role(empty_url, "home_api")
    migrate(url)
    with psycopg.connect(url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(statement)


def test_seed_keeps_a_product_that_is_already_there(empty_url, monkeypatch, tmp_path):
    url = as_role(empty_url, "home_api")
    monkeypatch.setattr(home_db, "MIGRATIONS", tmp_path)
    shutil.copy(MIGRATIONS / "001_stock.sql", tmp_path)
    migrate(url)
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO pantry.product (name, unit, default_location_id)"
            " VALUES ('MILK', 'each', 1)"
        )
    shutil.copy(MIGRATIONS / "002_shelf_life.sql", tmp_path)

    assert migrate(url) == ["002_shelf_life.sql"]
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT name, unit FROM pantry.product WHERE lower(name) = 'milk'"
        ).fetchall()
    assert rows == [("MILK", "each")]


def test_seeded_frozen_products_are_sold_frozen(empty_url):
    migrate(as_role(empty_url, "home_api"))
    with psycopg.connect(empty_url) as conn:
        rows = conn.execute(
            "SELECT name FROM pantry.product WHERE sold_frozen ORDER BY name"
        ).fetchall()
    assert rows == [("Frozen peas",), ("Vanilla ice cream",)]
