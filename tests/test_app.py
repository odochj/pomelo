import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import psycopg
import pytest


def add_product(client, name="Oats", unit="g", location=1):
    return client.post(
        "/products",
        data={"name": name, "unit": unit, "default_location_id": location},
    )


def move(client, db, kind, quantity, **extra):
    product = db.execute("SELECT product_id FROM pantry.product").fetchone()[0]
    data = {"product_id": product, "kind": kind, "quantity": quantity} | extra
    return client.post("/stock", data=data)


def held(db):
    return db.execute(
        "SELECT location_id, quantity FROM pantry.stock_on_hand ORDER BY 1"
    ).fetchall()


def test_health_and_pwa_files(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/static/manifest.webmanifest").json()["start_url"] == "/"
    assert client.get("/static/icon.svg").status_code == 200
    assert "manifest.webmanifest" in client.get("/").text


def test_health_is_503_without_the_database(client, monkeypatch):
    # nothing listens on port 1
    monkeypatch.setattr(client.app.state, "url", "postgresql://localhost:1/none")
    assert client.get("/health").status_code == 503


def test_add_and_list_a_product(client):
    page = add_product(client, "  Porridge   <oats> ")
    assert page.url.path == "/products"
    assert "Porridge &lt;oats&gt;" in page.text
    assert "0 g" in page.text
    assert "Porridge" in client.get("/").text


@pytest.mark.parametrize(
    "name,unit,location,code",
    [
        ("OATS", "g", 1, "duplicate"),
        ("  ", "g", 1, "input"),
        ("Rice", "kg", 1, "input"),
        ("Rice", "g", 99, "input"),
        ("Rice", "g", "abc", "input"),
        ("Rice", "g", "", "input"),
        ("x" * 201, "g", 1, "long"),
        ("x" * 100_000, "g", 1, "long"),
    ],
)
def test_bad_products_are_refused(client, db, name, unit, location, code):
    add_product(client)
    page = add_product(client, name, unit, location)
    assert page.url.params["error"] == code
    assert db.execute("SELECT count(*) FROM pantry.product").fetchone()[0] == 1


def test_stock_in_and_out(client, db):
    add_product(client)
    move(client, db, "in", "1000")
    move(client, db, "consume", "250")
    move(client, db, "discard", "0.5")
    move(client, db, "in", "100", location_id=3)

    assert held(db) == [(1, Decimal("749.5")), (3, Decimal("100"))]
    assert "749.5 g" in client.get("/").text
    assert "849.5 g" in client.get("/products").text


@pytest.mark.parametrize(
    "kind,quantity,extra,code",
    [
        ("consume", "11", {}, "stock"),
        ("discard", "1", {"location_id": 2}, "stock"),
        ("in", "0", {}, "input"),
        ("in", "-5", {}, "input"),
        ("in", "0.0001", {}, "precision"),
        ("in", "1.2345", {}, "precision"),
        ("in", "", {}, "input"),
        ("in", "1", {"location_id": 0}, "input"),
        ("in", "1", {"location_id": "abc"}, "input"),
        ("in", "1", {"product_id": "abc"}, "input"),
        ("in", "1", {"product_id": ""}, "input"),
        ("in", "NaN", {}, "input"),
        ("in", "Infinity", {}, "input"),
        ("in", "1e9", {}, "input"),
        ("in", "lots", {}, "input"),
        ("in", "1", {"location_id": 99}, "input"),
        ("in", "1", {"product_id": 99}, "input"),
        ("correct", "1", {}, "input"),
    ],
)
def test_bad_movements_are_refused(client, db, kind, quantity, extra, code):
    add_product(client)
    move(client, db, "in", "10")
    page = move(client, db, kind, quantity, **extra)
    assert page.url.params["error"] == code
    assert 'role="alert"' in page.text
    assert held(db) == [(1, Decimal("10"))]


def test_concurrent_removals_cannot_overdraw(client, db, app_url, empty_url):
    add_product(client)
    move(client, db, "in", "10")
    waiting = (
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )

    # the superuser watches: home_api cannot see other sessions' waits here
    with (
        ThreadPoolExecutor(2) as pool,
        psycopg.connect(empty_url, autocommit=True) as watcher,
    ):
        # holds back every insert, so both requests are in flight together
        with psycopg.connect(app_url) as blocker:
            blocker.execute("LOCK TABLE pantry.stock_movement IN SHARE MODE")
            requests = [
                pool.submit(move, client, db, "consume", "10") for _ in range(2)
            ]
            deadline = time.monotonic() + 4
            while watcher.execute(waiting).fetchone()[0] < 2:
                assert time.monotonic() < deadline, "requests never blocked"
                time.sleep(0.02)
        errors = [r.result().url.params.get("error") for r in requests]

    assert sorted(errors, key=str) == [None, "stock"]
    assert held(db) == []


def location_names(db):
    rows = db.execute("SELECT name FROM pantry.location ORDER BY location_id")
    return [name for (name,) in rows]


def test_add_and_rename_a_second_freezer(client, db):
    client.post("/locations", data={"name": " Garage  freezer ", "kind": "freezer"})
    client.post("/locations/3", data={"name": "Kitchen freezer"})

    assert location_names(db)[2:] == ["Kitchen freezer", "Garage freezer"]
    assert "Garage freezer" in client.get("/").text + client.get("/locations").text


@pytest.mark.parametrize(
    "path,data,code",
    [
        ("/locations", {"name": "FRIDGE", "kind": "fridge"}, "location_taken"),
        ("/locations", {"name": "  ", "kind": "fridge"}, "input"),
        ("/locations", {"name": "Shed", "kind": "shed"}, "input"),
        ("/locations", {"name": "x" * 101, "kind": "fridge"}, "location_long"),
        # zero-width space, joiner and byte order mark
        ("/locations", {"name": "Fri\u200bdge", "kind": "fridge"}, "location_taken"),
        (
            "/locations",
            {"name": "\ufeffFridge\u200d", "kind": "fridge"},
            "location_taken",
        ),
        ("/locations", {"name": "\u200b", "kind": "fridge"}, "input"),
        ("/locations/1", {"name": "Fri\u200bdge"}, "location_taken"),
        ("/locations/1", {"name": "fridge"}, "location_taken"),
        ("/locations/1", {"name": "x" * 101}, "location_long"),
        ("/locations/1", {}, "input"),
        ("/locations/99", {"name": "Shed"}, "input"),
        ("/locations/abc", {"name": "Shed"}, "input"),
    ],
)
def test_bad_locations_are_refused(client, db, path, data, code):
    page = client.post(path, data=data)

    assert page.url.path == "/locations"
    assert page.url.params["error"] == code
    assert location_names(db) == ["Pantry", "Fridge", "Freezer"]
