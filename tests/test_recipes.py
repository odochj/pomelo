"""Recipes, cookable-now, cooking and the shopping list. Every recipe here is
made up for the test."""

import html
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from pomelo import recipe_importer
from pomelo.app import app
from tests.conftest import apply_recipe_sql, as_role, needs_recipe_sql
from tests.test_recipe_importer import LOCAL, RECIPE_PAGE

pytestmark = needs_recipe_sql
PANTRY, FRIDGE, FREEZER = 1, 2, 3


@pytest.fixture
def kitchen(app_url, empty_url, monkeypatch):
    """A signed-in client of an app with the recipe tables and writer."""
    apply_recipe_sql(empty_url)
    monkeypatch.setenv("POMELO_POSTGRES_URL", app_url)
    monkeypatch.setenv(
        "POMELO_RECIPE_WRITER_POSTGRES_URL",
        as_role(empty_url, "pantry_recipe_writer"),
    )
    monkeypatch.setenv("POMELO_AUTH_DISABLED", "true")
    with TestClient(app) as client:
        client.headers["X-CSRF-Token"] = app.state.dev_csrf
        yield client


def today(db):
    sql = "SELECT (now() AT TIME ZONE 'Europe/London')::date"
    return db.execute(sql).fetchone()[0]


def product(client, db, name, unit="g", have=None, days=None, location=PANTRY):
    client.post(
        "/products",
        data={"name": name, "unit": unit, "default_location_id": location},
    )
    found = db.execute(
        "SELECT product_id FROM pantry.product WHERE name = %s", [name]
    ).fetchone()[0]
    if have:
        add(client, db, found, have, days, location)
    return found


def add(client, db, product_id, quantity, days=None, location=PANTRY):
    data = {
        "product_id": product_id,
        "kind": "in",
        "quantity": quantity,
        "location_id": location,
    }
    if days is not None:
        data["best_before"] = str(today(db) + timedelta(days))
    client.post("/stock", data=data)


def form(title, *lines, **more):
    """lines: (quantity, unit, name[, "optional"])"""
    lines = [(*line, "required")[:4] for line in lines]
    return {
        "title": title,
        "raw": [""] * len(lines),
        "quantity": [line[0] for line in lines],
        "unit": [line[1] for line in lines],
        "name": [line[2] for line in lines],
        "need": [line[3] for line in lines],
    } | more


def save(client, title, *lines, **more) -> int:
    page = client.post("/recipes", data=form(title, *lines, **more))
    found = re.fullmatch(r"/recipes/(\d+)", page.url.path)
    assert found, page.text
    return int(found[1])


def cookable(db):
    return {
        title: (missing, unmapped)
        for title, missing, unmapped in db.execute(
            "SELECT title, missing, unmapped FROM pantry.cookable"
        )
    }


def sections(client) -> dict:
    text = client.get("/recipes").text
    parts = re.split(r"<h2>(.*?)</h2>", text)
    return dict(zip(parts[1::2], parts[2::2]))


def on_hand(db, product_id) -> dict:
    return {
        location: float(quantity)
        for location, quantity in db.execute(
            "SELECT location_id, quantity FROM pantry.stock_on_hand"
            " WHERE product_id = %s",
            [product_id],
        )
    }


def test_a_typed_recipe_is_saved_as_manual(kitchen, db):
    oats = product(kitchen, db, "Oats", have=500)

    recipe = save(
        kitchen,
        "Lantern porridge",
        ("80", "g", "Oats"),
        ("", "", "moon salt", "optional"),
        servings="2",
        method="Warm it.\nStir it.",
    )

    row = db.execute(
        "SELECT title, origin, source_url, servings, method FROM pantry.recipe"
    ).fetchone()
    assert row == ("Lantern porridge", "manual", None, 2, "Warm it.\nStir it.")
    lines = db.execute(
        "SELECT raw_text, product_id, quantity, unit, optional"
        "  FROM pantry.recipe_ingredient ORDER BY position"
    ).fetchall()
    assert lines == [
        ("80 g Oats", oats, 80, "g", False),
        ("moon salt", None, None, None, True),
    ]
    assert "Warm it." in kitchen.get(f"/recipes/{recipe}").text


@pytest.mark.parametrize(
    "change",
    [
        {"title": " "},
        {"name": [""], "quantity": [""]},
        {"name": [""]},
        {"quantity": ["lots"]},
        {"quantity": ["0"]},
        {"quantity": ["-1"]},
        {"unit": ["bucket"]},
        {"servings": "0"},
        {"servings": "0.001"},
        {"servings": "9999.999"},
        {"source_url": "http://["},
        {"prep_minutes": "1.5"},
        {"source_url": "javascript:alert(1)"},
        {"method": "x" * 20_001},
        {"title": "a\x00b"},
    ],
    ids=lambda c: str(c)[:40],
)
def test_a_bad_recipe_is_not_saved_and_the_typing_is_kept(kitchen, db, change):
    data = form("Fog stew", ("1", "g", "Fog"), method="Keep me") | change

    page = kitchen.post("/recipes", data=data)

    assert page.status_code == 200 and 'role="alert"' in page.text
    if "method" not in change:
        assert "Keep me" in page.text
    assert db.execute("SELECT count(*) FROM pantry.recipe").fetchone()[0] == 0
    count = db.execute("SELECT count(*) FROM pantry.recipe_ingredient").fetchone()
    assert count[0] == 0


def test_another_row_can_be_asked_for(kitchen):
    row = kitchen.get("/recipes/new/row", headers={"HX-Request": "true"})

    assert 'name="quantity"' in row.text and "<html" not in row.text
    assert 'hx-get="/recipes/new/row"' in kitchen.get("/recipes/new").text


def test_an_unmatched_ingredient_is_reviewed_and_remembered(kitchen, db):
    beans = product(kitchen, db, "Beans", have=900)
    save(kitchen, "Cloud hash", ("200", "g", "sky beans"))
    save(kitchen, "Cloud soup", ("", "", "Sky  Beans!"))
    assert cookable(db) == {"Cloud hash": (0, 1), "Cloud soup": (0, 1)}
    review = kitchen.get("/review").text
    assert "Recipe ingredients to match" in review and "200 g sky beans" in review
    line = db.execute(
        "SELECT recipe_ingredient_id FROM pantry.recipe_ingredient ORDER BY 1"
    ).fetchone()[0]

    kitchen.post(f"/recipes/ingredients/{line}/product", data={"product_id": beans})

    assert cookable(db) == {"Cloud hash": (0, 0), "Cloud soup": (0, 0)}
    assert "to match" not in kitchen.get("/review").text
    save(kitchen, "Cloud pie", ("1", "kg", "sky beans"))  # no asking this time
    assert cookable(db)["Cloud pie"] == (1, 0)


@pytest.mark.parametrize(
    "unit,need,have_unit,have,missing",
    [
        ("g", "500", "g", 500, 0),
        ("g", "501", "g", 500, 1),
        ("kg", "0.5", "g", 500, 0),
        ("kg", "0.6", "g", 500, 1),
        ("tbsp", "2", "ml", 30, 0),
        ("tbsp", "3", "ml", 30, 1),
        ("l", "1", "ml", 999, 1),
        ("", "3", "each", 3, 0),
        ("", "4", "each", 3, 1),
        # units that do not convert: having some is enough, and it is said
        ("tsp", "9999", "g", 1, 0),
        ("g", "9999", "each", 1, 0),
    ],
)
def test_units(kitchen, db, unit, need, have_unit, have, missing):
    product(kitchen, db, "Thing", unit=have_unit, have=have)

    save(kitchen, "Unit test bake", (need, unit, "Thing"))

    assert cookable(db) == {"Unit test bake": (missing, 0)}


def test_lines_of_one_product_add_up(kitchen, db):
    product(kitchen, db, "Flour", have=300)
    save(kitchen, "Twice bread", ("200", "g", "Flour"), ("200", "g", "Flour"))

    assert cookable(db) == {"Twice bread": (1, 0)}


def test_full_almost_and_the_ranking_by_what_is_expiring(kitchen, db):
    product(kitchen, db, "Rice", have=500, days=200)
    product(kitchen, db, "Cream", "ml", have=200, days=1, location=FRIDGE)
    product(kitchen, db, "Leek", "each", have=2, days=2, location=FRIDGE)
    product(kitchen, db, "Saffron")  # none in stock
    product(kitchen, db, "Truffle")
    save(kitchen, "A plain rice", ("100", "g", "Rice"))
    save(kitchen, "B creamed rice", ("100", "g", "Rice"), ("50", "ml", "Cream"))
    save(kitchen, "C leek cream", ("1", "", "Leek"), ("50", "ml", "Cream"))
    save(kitchen, "D gold rice", ("100", "g", "Rice"), ("1", "g", "Saffron"))
    save(kitchen, "E gold truffle", ("1", "g", "Truffle"), ("1", "g", "Saffron"))
    save(
        kitchen,
        "F rice, truffle if any",
        ("1", "g", "Rice"),
        ("1", "g", "Truffle", "optional"),
    )

    shown = sections(kitchen)

    full = re.findall(r'<a href="/recipes/\d+">(.*?)</a>', shown["Can make now"])
    assert full == [
        "C leek cream",  # two expiring
        "B creamed rice",  # one
        "A plain rice",
        "F rice, truffle if any",
    ]
    assert "uses 2 expiring soon" in shown["Can make now"]
    assert "D gold rice</a>: needs Saffron" in shown["Missing one thing"]
    assert "E gold truffle" not in shown["Missing one thing"]
    assert "E gold truffle" in shown["Other recipes"]


def test_past_stock_is_flagged(kitchen, db):
    product(kitchen, db, "Ham", have=100, days=-1, location=FRIDGE)
    recipe = save(kitchen, "Old toast", ("10", "g", "Ham"))

    assert "past its date" in sections(kitchen)["Can make now"]
    assert "past its date" in kitchen.get(f"/recipes/{recipe}/cook").text


def test_add_the_missing_item_to_the_shopping_list(kitchen, db):
    sugar = product(kitchen, db, "Sugar", have=100)
    recipe = save(kitchen, "Sweet air", ("250", "g", "Sugar"))
    assert f'name="product_id" value="{sugar}"' in kitchen.get("/recipes").text

    for _ in range(2):
        page = kitchen.post(f"/recipes/{recipe}/shop", data={"product_id": sugar})

    assert page.url.path == "/shopping" and "150 g" in page.text
    rows = db.execute(
        "SELECT shopping_list_item_id, product_id, quantity"
        "  FROM pantry.shopping_list_item"
    ).fetchall()
    assert [r[1:] for r in rows] == [(sugar, 150)]
    kitchen.post(f"/shopping/{rows[0][0]}/done")
    assert "Nothing to buy" in kitchen.get("/shopping").text


def test_only_a_missing_item_can_be_added(kitchen, db):
    salt = product(kitchen, db, "Salt", have=100)
    recipe = save(kitchen, "Brine", ("1", "g", "Salt"))

    page = kitchen.post(f"/recipes/{recipe}/shop", data={"product_id": salt})

    assert page.url.params["error"] == "input"


def cook(client, recipe, amounts: dict, key=None, **more):
    text = client.get(f"/recipes/{recipe}/cook").text
    key = key or re.search(r'name="key" value="([^"]+)"', text)[1]
    data = {
        "key": key,
        "product_id": list(amounts),
        "amount": [str(a) for a in amounts.values()],
    } | more
    return client.post(f"/recipes/{recipe}/cook", data=data)


def meals(db):
    return db.execute(
        "SELECT m.meal_id, s.product_id, s.location_id, s.kind, s.quantity"
        "  FROM pantry.meal m LEFT JOIN pantry.stock_movement s USING (meal_id)"
        " ORDER BY m.meal_id, s.stock_movement_id"
    ).fetchall()


def test_cooking_takes_what_was_used(kitchen, db):
    milk = product(kitchen, db, "Oat milk", "ml", have=300, days=9, location=FRIDGE)
    add(kitchen, db, milk, 500, days=1, location=FREEZER)
    add(kitchen, db, milk, 100, days=2, location=PANTRY)
    nuts = product(kitchen, db, "Nuts", have=50)
    recipe = save(kitchen, "Nut cloud", ("250", "ml", "Oat milk"), ("20", "g", "Nuts"))
    page = kitchen.get(f"/recipes/{recipe}/cook").text
    assert 'name="amount" inputmode="decimal" value="250"' in page

    done = cook(kitchen, recipe, {milk: 350, nuts: 0})  # adjusted before saving

    assert done.url.path == "/recipes"
    taken = [(m[2], m[3], float(m[4])) for m in meals(db)]
    # soonest first, the freezer only when the rest is gone
    assert taken == [(PANTRY, "consume", -100), (FRIDGE, "consume", -250)]
    assert on_hand(db, milk) == {FRIDGE: 50, FREEZER: 500}
    assert on_hand(db, nuts) == {PANTRY: 50}


def test_more_than_recorded_needs_a_confirm(kitchen, db):
    jam = product(kitchen, db, "Jam", have=100)
    tea = product(kitchen, db, "Tea", have=10)
    recipe = save(kitchen, "Jam tea", ("10", "g", "Jam"), ("1", "g", "Tea"))

    asked = cook(kitchen, recipe, {jam: 150, tea: 1})

    assert "Nothing has been saved yet" in asked.text and 'value="150"' in asked.text
    assert meals(db) == []
    assert on_hand(db, jam) == {PANTRY: 100} and on_hand(db, tea) == {PANTRY: 10}

    cook(kitchen, recipe, {jam: 150, tea: 1}, use_up="true")

    assert on_hand(db, jam) == {}  # used up, never below nothing
    assert on_hand(db, tea) == {PANTRY: 9}


def test_saving_twice_makes_one_meal(kitchen, db):
    jam = product(kitchen, db, "Jam", have=100)
    recipe = save(kitchen, "Spoon of jam", ("10", "g", "Jam"))

    for _ in range(2):
        cook(kitchen, recipe, {jam: 10}, key="k" * 20)

    assert len(meals(db)) == 1 and on_hand(db, jam) == {PANTRY: 90}


@pytest.mark.parametrize("amount", ["-5", "nan", "inf", "much", "1e9"])
def test_a_bad_amount_changes_nothing(kitchen, db, amount):
    jam = product(kitchen, db, "Jam", have=100)
    recipe = save(kitchen, "Spoon of jam", ("10", "g", "Jam"))

    page = cook(kitchen, recipe, {jam: amount})

    assert "Check the amounts" in page.text and meals(db) == []


def test_only_the_recipes_products_can_be_taken(kitchen, db):
    jam = product(kitchen, db, "Jam", have=100)
    other = product(kitchen, db, "Gold", have=100)
    recipe = save(kitchen, "Spoon of jam", ("10", "g", "Jam"))

    page = cook(kitchen, recipe, {jam: 1, other: 100})

    assert "Check the amounts" in page.text and on_hand(db, other) == {PANTRY: 100}


def test_import_previews_then_saves_on_confirmation(kitchen, db, site, monkeypatch):
    site.pages["/r"] = RECIPE_PAGE
    monkeypatch.setattr(
        recipe_importer,
        "import_recipe",
        partial(recipe_importer.import_recipe, **LOCAL),
    )

    preview = kitchen.post("/recipes/import", data={"url": site.url("/r")})

    assert "Nothing is saved until you press Save" in preview.text
    assert 'value="Paper boat bake"' in preview.text
    assert db.execute("SELECT count(*) FROM pantry.recipe").fetchone()[0] == 0
    typed = {"raw": ["200g boat flour"], "source_url": site.url("/r")}
    line = ("200", "g", "boat flour")
    recipe = save(kitchen, "Paper boat bake", line, **typed)

    row = db.execute("SELECT origin, source_url FROM pantry.recipe").fetchone()
    assert row == ("imported_url", site.url("/r"))
    assert "200g boat flour" in kitchen.get(f"/recipes/{recipe}").text
    again = kitchen.post("/recipes", data=form("Again", line, **typed))
    assert "already saved" in again.text


def test_import_refuses_an_address_on_this_machine(kitchen, site):
    site.pages["/r"] = RECIPE_PAGE

    page = kitchen.post("/recipes/import", data={"url": site.url("/r")})

    assert "That address is not allowed" in page.text and site.requests == []


def test_without_the_writer_nothing_can_be_added(kitchen, db, monkeypatch):
    monkeypatch.setattr(app.state, "recipe_url", "")

    assert kitchen.get("/recipes/new").url.params["error"] == "recipes_off"
    page = kitchen.post("/recipes", data=form("x", ("1", "g", "y")))
    assert page.url.params["error"] == "recipes_off"
    assert "cannot be added" in kitchen.get("/recipes").text


def test_the_tables_made_while_running_are_picked_up(app_url, empty_url, monkeypatch):
    monkeypatch.setenv("POMELO_POSTGRES_URL", app_url)
    monkeypatch.setenv("POMELO_AUTH_DISABLED", "true")
    with TestClient(app) as client:
        assert "not there yet" in client.get("/recipes").text
        assert client.get("/review").status_code == 200
        assert client.get("/shopping").status_code == 200

        apply_recipe_sql(empty_url)

        assert "What can I cook?" in client.get("/recipes").text
        assert "Can make now" in client.get("/recipes").text


RECIPE_TABLES = ("pantry.recipe", "pantry.recipe_ingredient")


@pytest.mark.parametrize("role", ["pomelo", "ingestor", "ai_worker"])
def test_no_other_role_can_write_a_recipe(kitchen, empty_url, role):
    with psycopg.connect(empty_url) as conn:
        for table in RECIPE_TABLES:
            may = conn.execute(
                "SELECT has_table_privilege(%s, %s,"
                " 'INSERT, UPDATE, DELETE, TRUNCATE')",
                [role, table],
            ).fetchone()[0]
            assert may is False, table
    with psycopg.connect(as_role(empty_url, role)) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO pantry.recipe (title, origin) VALUES ('x', 'manual')"
            )


def test_ai_worker_has_nothing_on_pantry(kitchen, empty_url):
    with psycopg.connect(empty_url) as conn:
        assert not conn.execute(
            "SELECT has_schema_privilege('ai_worker', 'pantry', 'USAGE, CREATE')"
        ).fetchone()[0]
        held = conn.execute(
            "SELECT relname FROM pg_class"
            " WHERE relnamespace = 'pantry'::regnamespace"
            "   AND relkind IN ('r', 'v')"
            "   AND has_table_privilege('ai_worker', oid,"
            "       'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES')"
        ).fetchall()
    assert held == []


def test_origin_is_only_manual_or_imported(kitchen, empty_url):
    with psycopg.connect(as_role(empty_url, "pantry_recipe_writer")) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO pantry.recipe (title, origin) VALUES ('x', 'ai')")


def edit_form(client, recipe) -> dict:
    """What the edit page would send back, unchanged."""
    text = client.get(f"/recipes/{recipe}/edit").text
    assert f'action="/recipes/{recipe}"' in text and 'name="source_url"' not in text
    rows = text.split("<fieldset>")[1:]

    def value(row, name):
        return html.unescape(re.search(rf'name="{name}"[^>]*value="([^"]*)"', row)[1])

    def chosen(row, name):
        block = re.search(rf'<select name="{name}">(.*?)</select>', row, re.S)[1]
        found = re.search(r"<option(?: value=\"(\w*)\")? selected>([^<]*)", block)
        return (found[1] or found[2]) if found else ""

    return {
        "title": re.search(r'name="title"[^>]*value="([^"]*)"', text)[1],
        "raw": [value(r, "raw") for r in rows],
        "quantity": [value(r, "quantity") for r in rows],
        "unit": [chosen(r, "unit") for r in rows],
        "name": [value(r, "name") for r in rows],
        "need": [chosen(r, "need") or "required" for r in rows],
        "line_id": [value(r, "line_id") for r in rows],
    }


def stored_lines(db):
    return db.execute(
        "SELECT raw_text, product_id, quantity, unit, optional"
        "  FROM pantry.recipe_ingredient ORDER BY position"
    ).fetchall()


def test_edit_keeps_what_was_not_changed(kitchen, db):
    oats = product(kitchen, db, "Oats")
    beans = product(kitchen, db, "Beans")
    recipe = save(
        kitchen,
        "Before",
        ("80", "g", "Oats"),
        ("2", "", "sky beans"),
        ("", "", "moon salt", "optional"),
    )
    line = db.execute(
        "SELECT recipe_ingredient_id FROM pantry.recipe_ingredient WHERE position = 2"
    ).fetchone()[0]
    kitchen.post(f"/recipes/ingredients/{line}/product", data={"product_id": beans})
    db.execute("DELETE FROM pantry.product_alias")  # the line itself must keep it
    before = stored_lines(db)

    same = edit_form(kitchen, recipe)
    kitchen.post(f"/recipes/{recipe}", data=same | {"title": "After"})

    assert stored_lines(db) == before
    assert db.execute("SELECT title FROM pantry.recipe").fetchone()[0] == "After"

    changed = edit_form(kitchen, recipe)
    changed["quantity"][0] = "100"
    kitchen.post(f"/recipes/{recipe}", data=changed)

    assert stored_lines(db)[0] == ("100 g Oats", oats, 100, "g", False)
    assert stored_lines(db)[1:] == before[1:]


def test_an_imported_recipes_source_cannot_be_changed(kitchen, db):
    url = "https://recipes.test/boat"
    recipe = save(kitchen, "Boat", ("1", "g", "tar"), source_url=url)

    data = form("Renamed", ("1", "g", "tar")) | {
        "source_url": "https://elsewhere.test/",
        "origin": "manual",
    }
    kitchen.post(f"/recipes/{recipe}", data=data)

    row = db.execute("SELECT title, origin, source_url FROM pantry.recipe").fetchone()
    assert row == ("Renamed", "imported_url", url)


def test_a_bad_edit_changes_nothing(kitchen, db):
    recipe = save(kitchen, "Keep", ("1", "g", "tar"))

    page = kitchen.post(f"/recipes/{recipe}", data=form("", ("2", "g", "tar")))

    assert 'role="alert"' in page.text
    assert stored_lines(db)[0][0] == "1 g tar"
    assert db.execute("SELECT title FROM pantry.recipe").fetchone()[0] == "Keep"


def test_delete_asks_first_and_keeps_the_meals(kitchen, db):
    jam = product(kitchen, db, "Jam", have=100)
    recipe = save(kitchen, "Spoon of jam", ("10", "g", "Jam"))
    cook(kitchen, recipe, {jam: 10})
    assert "Delete Spoon of jam?" in kitchen.get(f"/recipes/{recipe}/delete").text

    asked = kitchen.post(f"/recipes/{recipe}/delete")
    assert asked.url.path == f"/recipes/{recipe}/delete"
    assert db.execute("SELECT count(*) FROM pantry.recipe").fetchone()[0] == 1

    done = kitchen.post(f"/recipes/{recipe}/delete", data={"confirm": "yes"})

    assert done.url.path == "/recipes"
    assert db.execute("SELECT count(*) FROM pantry.recipe").fetchone()[0] == 0
    assert stored_lines(db) == []
    meal = db.execute("SELECT recipe_id, title FROM pantry.meal").fetchall()
    assert meal == [(None, "Spoon of jam")]
    assert on_hand(db, jam) == {PANTRY: 90}


@pytest.mark.parametrize("path", ["", "/delete"])
def test_edit_and_delete_need_the_csrf_token(kitchen, db, path):
    recipe = save(kitchen, "Keep", ("1", "g", "tar"))
    del kitchen.headers["X-CSRF-Token"]

    page = kitchen.post(f"/recipes/{recipe}{path}", data={"confirm": "yes"})

    assert page.status_code == 403
    assert db.execute("SELECT title FROM pantry.recipe").fetchone()[0] == "Keep"


def test_a_shortfall_too_big_for_the_list(kitchen, db):
    flour = product(kitchen, db, "Flour")
    lines = [("999999", "kg", "Flour")] * 11
    recipe = save(kitchen, "Mountain", *lines)

    page = kitchen.post(f"/recipes/{recipe}/shop", data={"product_id": flour})

    assert page.url.params["error"] == "too_much"


@pytest.mark.parametrize("used", [10, 0])
def test_two_saves_at_once_make_one_meal(kitchen, db, used):
    jam = product(kitchen, db, "Jam", have=100)
    recipe = save(kitchen, "Spoon of jam", ("10", "g", "Jam"))

    with ThreadPoolExecutor(8) as pool:
        codes = list(
            pool.map(
                lambda _: cook(kitchen, recipe, {jam: used}, key="k" * 20).status_code,
                range(8),
            )
        )

    assert set(codes) == {200}
    assert db.execute("SELECT count(*) FROM pantry.meal").fetchone()[0] == 1
    assert on_hand(db, jam) == {PANTRY: 100 - used}


def test_a_failing_recipe_migration_leaves_the_rest_working(
    app_url, empty_url, monkeypatch
):
    apply_recipe_sql(empty_url)
    with psycopg.connect(empty_url, autocommit=True) as conn:
        conn.execute("CREATE TABLE pantry.meal (in_the_way int)")
    monkeypatch.setenv("POMELO_POSTGRES_URL", app_url)
    monkeypatch.setenv(
        "POMELO_RECIPE_WRITER_POSTGRES_URL",
        as_role(empty_url, "pantry_recipe_writer"),
    )
    monkeypatch.setenv("POMELO_AUTH_DISABLED", "true")

    with TestClient(app) as client:
        for path in ("/", "/review", "/products", "/locations", "/shopping"):
            assert client.get(path).status_code == 200, path
        assert "could not be set up" in client.get("/recipes").text
        assert client.get("/recipes/new").url.params["error"] == "recipes_off"
        assert client.get("/recipes/1/cook").url.path == "/recipes"


def test_recipes_are_written_in_one_place_only():
    root = Path(recipe_importer.__file__).parent
    pattern = re.compile(
        r"(INSERT INTO|UPDATE|DELETE FROM)\s+pantry\.recipe(_ingredient)?\b"
    )
    writers = [p for p in root.rglob("*.py") if pattern.search(p.read_text())]
    assert writers == [root / "recipes.py"]
    # and only ever through the writer's connection
    text = (root / "recipes.py").read_text()
    calls = re.findall(
        r"(\w+)\.execute\(\s*\"(?:INSERT INTO|UPDATE|DELETE FROM) pantry\.recipe", text
    )
    assert calls and set(calls) == {"writer"}


WHOLE = "2 x 400g tins tomatoes"  # parse_line cannot split this


def imported_line(client, db, quantity="800"):
    """A recipe with one unsplittable line, matched to a product by hand."""
    tomatoes = product(client, db, "Tomatoes")
    recipe = save(
        client,
        "Tin supper",
        (quantity, "g" if quantity else "", WHOLE),
        raw=[WHOLE],
        source_url="https://recipes.test/tin",
    )
    line = db.execute(
        "SELECT recipe_ingredient_id FROM pantry.recipe_ingredient"
    ).fetchone()[0]
    client.post(f"/recipes/ingredients/{line}/product", data={"product_id": tomatoes})
    db.execute("DELETE FROM pantry.product_alias")  # only the line remembers
    return recipe, tomatoes, line


@pytest.mark.parametrize("before", ["800", ""])
def test_changing_the_amount_of_a_whole_line_keeps_text_and_match(kitchen, db, before):
    recipe, tomatoes, line = imported_line(kitchen, db, before)
    data = edit_form(kitchen, recipe)
    assert data["name"] == [WHOLE]
    data["quantity"], data["unit"] = ["900"], ["g"]

    kitchen.post(f"/recipes/{recipe}", data=data)

    assert stored_lines(db) == [(WHOLE, tomatoes, 900, "g", False)]
    assert db.execute(
        "SELECT recipe_ingredient_id FROM pantry.recipe_ingredient"
    ).fetchall() == [(line,)]


def test_a_reworded_whole_line_gets_nothing_put_in_front(kitchen, db):
    recipe, _, _ = imported_line(kitchen, db)
    data = edit_form(kitchen, recipe)
    data["name"] = ["2 x 400g tins plum tomatoes"]

    kitchen.post(f"/recipes/{recipe}", data=data)

    assert stored_lines(db) == [("2 x 400g tins plum tomatoes", None, 800, "g", False)]


def test_a_wordy_whole_line_is_not_prefixed_either(kitchen, db):
    salt = product(kitchen, db, "a handful of salt")
    recipe = save(kitchen, "Pinch", ("", "", "a handful of salt"))
    data = edit_form(kitchen, recipe)
    data["quantity"] = ["3"]

    kitchen.post(f"/recipes/{recipe}", data=data)

    assert stored_lines(db) == [("a handful of salt", salt, 3, None, False)]


def test_lines_written_alike_are_told_apart(kitchen, db, empty_url):
    jam = product(kitchen, db, "Jam")
    recipe = save(kitchen, "Twice", ("1", "g", "goo"), ("1", "g", "goo"))
    ids = [
        r[0]
        for r in db.execute(
            "SELECT recipe_ingredient_id FROM pantry.recipe_ingredient ORDER BY 1"
        )
    ]
    with psycopg.connect(as_role(empty_url, "pantry_recipe_writer")) as writer:
        writer.execute("UPDATE pantry.recipe_ingredient SET product_id = %s", [jam])
    data = edit_form(kitchen, recipe)
    data["quantity"][1] = "2"

    for _ in range(2):  # the same form sent twice keeps the matches
        kitchen.post(f"/recipes/{recipe}", data=data)

    assert stored_lines(db) == [
        ("1 g goo", jam, 1, "g", False),
        ("2 g goo", jam, 2, "g", False),
    ]
    assert [
        r[0]
        for r in db.execute(
            "SELECT recipe_ingredient_id FROM pantry.recipe_ingredient ORDER BY 1"
        )
    ] == ids


def test_a_cleared_line_is_removed_and_a_new_one_added(kitchen, db):
    recipe = save(kitchen, "Swap", ("1", "g", "ash"), ("2", "g", "bark"))
    data = edit_form(kitchen, recipe)
    data["name"][0] = data["quantity"][0] = ""
    for key, value in zip(
        ("raw", "quantity", "unit", "name", "need", "line_id"),
        ("", "3", "g", "moss", "required", ""),
    ):
        data[key].append(value)

    kitchen.post(f"/recipes/{recipe}", data=data)

    assert [line[0] for line in stored_lines(db)] == ["2 g bark", "3 g moss"]
