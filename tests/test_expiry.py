import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest

from pomelo import db as pomelo_db
from pomelo import stock as pomelo_stock
from pomelo.db import MIGRATIONS, migrate
from pomelo.rules import MUST_CONFIRM
from tests.conftest import as_role

PANTRY, FRIDGE, FREEZER = 1, 2, 3


@pytest.fixture
def today(db):
    return db.execute("SELECT (now() AT TIME ZONE 'Europe/London')::date").fetchone()[0]


def product(client, db, category="poultry", name="Thing"):
    client.post(
        "/products",
        data={
            "name": name,
            "unit": "g",
            "default_location_id": FRIDGE,
            "food_category": category,
        },
    )
    return db.execute(
        "SELECT product_id FROM pantry.product WHERE name = %s", [name]
    ).fetchone()[0]


def stock(client, product_id, kind="in", quantity="100", **extra):
    data = {"product_id": product_id, "kind": kind, "quantity": quantity}
    data |= {"box_for": product_id} | extra
    return client.post("/stock", data=data)


def lots(db, today):
    """(location, days from today, provenance, quantity) of each lot in stock."""
    return [
        (place, None if date is None else (date - today).days, how, int(quantity))
        for place, date, how, quantity in db.execute(
            "SELECT location_id, best_before, date_provenance, quantity"
            "  FROM pantry.lot_on_hand ORDER BY stock_lot_id"
        )
    ]


def lot_id(db):
    return db.execute("SELECT max(stock_lot_id) FROM pantry.lot_on_hand").fetchone()[0]


@pytest.mark.parametrize(
    "category,place,days,how",
    [
        ("poultry", FRIDGE, 1, "default"),
        ("poultry", FREEZER, 60, "default"),
        ("pasta", PANTRY, 365, "default"),
        ("pasta", FRIDGE, None, "none"),  # no figure
        ("", FRIDGE, None, "none"),  # no category
    ],
)
def test_estimated_date(client, db, today, category, place, days, how):
    stock(client, product(client, db, category), location_id=place)

    assert lots(db, today) == [(place, days, how, 100)]


def test_entered_date_wins(client, db, today):
    stock(client, product(client, db), best_before=str(today + timedelta(9)))

    assert lots(db, today) == [(FRIDGE, 9, "printed", 100)]
    assert "(entered)" in client.get("/").text


@pytest.mark.parametrize("text", ["soon", "9999-12-31", "0001-01-01"])
def test_unusable_date_is_refused(client, db, today, text):
    page = stock(client, product(client, db), best_before=text)

    assert page.url.params["error"] == "input"
    assert lots(db, today) == []


def test_shelf_life_row_is_recorded(client, db):
    stock(client, product(client, db))

    used = db.execute("SELECT shelf_category, shelf_kind FROM pantry.stock_lot")
    assert used.fetchall() == [("poultry", "fridge")]


def test_not_recommended_warns_and_differs_from_no_figure(client, db, today):
    page = stock(client, product(client, db, "milk"), location_id=FREEZER)
    assert page.url.params["warning"] == "not_recommended"
    assert "not recommended" in page.text

    page = stock(client, product(client, db, "pasta", "Other"), location_id=FREEZER)
    assert "warning" not in page.url.params

    queue = client.get("/review").text
    assert "not recommended here" in queue and "no date" in queue


def test_undated_then_soonest_lots_are_used_first(client, db, today):
    thing = product(client, db, "")
    stock(client, thing)
    stock(client, thing, best_before=str(today + timedelta(9)))
    stock(client, thing, best_before=str(today + timedelta(2)))

    stock(client, thing, "consume", "150")

    assert lots(db, today) == [
        (FRIDGE, 9, "printed", 100),
        (FRIDGE, 2, "printed", 50),
    ]


def test_thawed_food_gets_one_day_and_cannot_be_refrozen_for_longer(client, db, today):
    thing = product(client, db)
    stock(client, thing, location_id=FREEZER)
    stock(client, thing, "move", location_id=FREEZER, to_location_id=FRIDGE)
    assert lots(db, today) == [(FRIDGE, 1, "default", 100)]

    stock(client, thing, "move", location_id=FRIDGE, to_location_id=FREEZER)
    assert lots(db, today) == [(FREEZER, 1, "default", 100)]


def test_freezing_redates_part_of_a_lot(client, db, today):
    thing = product(client, db)
    stock(client, thing)
    stock(client, thing, "move", "40", to_location_id=FREEZER)

    assert lots(db, today) == [(FRIDGE, 1, "default", 60), (FREEZER, 60, "default", 40)]


@pytest.mark.parametrize("target", [FREEZER, PANTRY])
def test_moving_never_rescues_expired_food(client, db, today, target):
    thing = product(client, db)
    stock(client, thing, best_before=str(today - timedelta(1)))
    stock(client, thing, "move", to_location_id=target)

    assert lots(db, today) == [(target, -1, "printed", 100)]


@pytest.mark.parametrize(
    "extra", [{}, {"to_location_id": FRIDGE}, {"to_location_id": 99}]
)
def test_bad_move_is_refused(client, db, today, extra):
    thing = product(client, db)
    stock(client, thing)

    assert stock(client, thing, "move", **extra).url.params["error"] == "input"
    assert lots(db, today) == [(FRIDGE, 1, "default", 100)]


@pytest.mark.parametrize(
    "category,days,listed",
    [
        ("poultry", 30, False),  # entered
        ("pasta", 3, True),
        ("pasta", 4, False),
        ("pasta", -1, True),
    ],
)
def test_queue_lists_stock_near_its_date(client, db, today, category, days, listed):
    stock(
        client, product(client, db, category), best_before=str(today + timedelta(days))
    )

    assert ("Thing" in client.get("/review").text) is listed


def test_queue_window_is_configurable(client, db, today):
    client.app.state.expiry_days = 10
    stock(client, product(client, db, "pasta"), best_before=str(today + timedelta(8)))

    assert "use soon" in client.get("/review").text


def test_fresh_estimate_is_queued_until_confirmed(client, db, today):
    stock(client, product(client, db, "hard_cheese"))
    assert "check the printed use-by date" in client.get("/review").text

    page = client.post(f"/review/{lot_id(db)}/confirm")

    assert "Nothing to check" in page.text


def test_product_without_category_is_queued_then_dated_by_the_picker(client, db, today):
    thing = product(client, db, "")
    stock(client, thing, location_id=PANTRY)
    assert "no date" in client.get("/review").text

    client.post(f"/products/{thing}/category", data={"food_category": "pasta"})

    assert lots(db, today) == [(PANTRY, 365, "default", 100)]
    assert "Nothing to check" in client.get("/review").text


def test_unknown_category_is_refused(client, db):
    thing = product(client, db, "")
    page = client.post(f"/products/{thing}/category", data={"food_category": "x"})

    assert page.url.params["error"] == "input"
    page = client.post(
        "/products",
        data={
            "name": "Another",
            "unit": "g",
            "default_location_id": 1,
            "food_category": "x",
        },
    )
    assert page.url.params["error"] == "input"


@pytest.mark.parametrize(
    "category,corrected,next_days,how",
    [
        ("pasta", 20, 20, "learned"),
        ("poultry", 6, 1, "default"),  # must-confirm: never longer than the default
        ("hard_cheese", 10, 10, "learned"),
    ],
)
def test_corrected_date_is_learned(
    client, db, today, category, corrected, next_days, how
):
    thing = product(client, db, category)
    stock(client, thing)
    client.post(
        f"/review/{lot_id(db)}/date",
        data={"best_before": str(today + timedelta(corrected))},
    )
    stock(client, thing)

    assert [(d, h) for _, d, h, _ in lots(db, today)] == [
        (corrected, "printed"),
        (next_days, how),
    ]


def test_discard_from_the_queue(client, db, today):
    stock(client, product(client, db))
    lot = lot_id(db)

    client.post(f"/review/{lot}/discard")

    assert lots(db, today) == []
    assert client.post(f"/review/{lot}/discard").url.params["error"] == "gone"
    assert db.execute(
        "SELECT sum(quantity) FROM pantry.stock_movement WHERE kind = 'discard'"
    ).fetchone() == (Decimal(-100),)


@pytest.mark.parametrize("path", ["1/date", "abc/confirm", "999/confirm"])
def test_bad_review_requests(client, path):
    page = client.post(f"/review/{path}", data={"best_before": "soon"})

    assert page.url.path == "/review" and page.url.params["error"]


def test_invisible_characters_are_stripped_from_product_names(client, db):
    product(client, db, name="Oats")
    page = client.post(
        "/products",
        data={"name": "Oa\u200bts\ufeff", "unit": "g", "default_location_id": 1},
    )

    assert page.url.params["error"] == "duplicate"


def test_earlier_movements_get_an_undated_lot(empty_url, monkeypatch, tmp_path):
    url = as_role(empty_url, "pomelo")
    monkeypatch.setattr(pomelo_db, "MIGRATIONS", tmp_path)
    for name in ("001_stock.sql", "002_shelf_life.sql"):
        shutil.copy(MIGRATIONS / name, tmp_path)
    migrate(url)
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO pantry.stock_movement"
            " (product_id, location_id, kind, quantity)"
            " SELECT min(product_id), 1, 'in', 5 FROM pantry.product"
        )
    shutil.copy(MIGRATIONS / "003_expiry.sql", tmp_path)
    migrate(url)

    with psycopg.connect(url) as conn:
        held = conn.execute(
            "SELECT quantity, date_provenance, backfilled FROM pantry.lot_on_hand"
        ).fetchall()
    assert held == [(5, "none", True)]


def correct(client, db, today, days):
    day = str(today + timedelta(days))
    return client.post(f"/review/{lot_id(db)}/date", data={"best_before": day})


def move(client, product_id, source, target):
    return stock(client, product_id, "move", location_id=source, to_location_id=target)


@pytest.mark.parametrize("category", ["poultry", ""])
def test_no_date_is_learned_without_a_shelf_life_row(client, db, today, category):
    # the pantry has no poultry figure
    thing = product(client, db, category)
    stock(client, thing, location_id=PANTRY)
    correct(client, db, today, 10)
    stock(client, thing, location_id=PANTRY)

    assert lots(db, today)[1] == (PANTRY, None, "none", 100)


@pytest.mark.parametrize("target", [FRIDGE, FREEZER])
def test_moving_an_undated_perishable_leaves_it_undated(client, db, today, target):
    thing = product(client, db)
    stock(client, thing, location_id=PANTRY)
    db.execute("UPDATE pantry.stock_lot SET stocked_on = stocked_on - 7")

    move(client, thing, PANTRY, target)

    assert lots(db, today) == [(target, None, "none", 100)]
    assert "no date" in client.get("/review").text
    moved = db.execute("SELECT stocked_on FROM pantry.lot_on_hand").fetchone()[0]
    assert moved == today - timedelta(7)


def test_a_category_given_after_a_move_does_not_date_the_lot(client, db, today):
    thing = product(client, db, "")
    stock(client, thing, location_id=PANTRY)
    move(client, thing, PANTRY, FRIDGE)

    client.post(f"/products/{thing}/category", data={"food_category": "poultry"})

    assert lots(db, today) == [(FRIDGE, None, "none", 100)]


@pytest.mark.parametrize("category", ["poultry", ""])
def test_undated_perishable_cannot_be_confirmed(client, db, category):
    stock(client, product(client, db, category), location_id=PANTRY)
    assert "/confirm" not in client.get("/review").text

    page = client.post(f"/review/{lot_id(db)}/confirm")

    assert page.url.params["error"] == "needs_date"
    assert "no date" in page.text


def test_confirmed_lot_returns_if_the_food_turns_out_perishable(client, db):
    thing = product(client, db, "pasta")
    stock(client, thing)  # no fridge figure for pasta
    assert "Nothing to check" in client.post(f"/review/{lot_id(db)}/confirm").text
    db.execute("UPDATE pantry.product SET food_category = 'bread'")
    assert "Nothing to check" in client.get("/review").text

    db.execute("UPDATE pantry.product SET food_category = 'poultry'")

    assert "no date" in client.get("/review").text


def test_thawed_food_keeps_a_sooner_date(client, db, today):
    thing = product(client, db)
    stock(client, thing, location_id=FREEZER)
    correct(client, db, today, 0)

    move(client, thing, FREEZER, FRIDGE)

    assert lots(db, today) == [(FRIDGE, 0, "printed", 100)]


@pytest.mark.parametrize("entered,expected", [(9, (1, "default")), (0, (0, "printed"))])
def test_pantry_to_fridge_takes_the_sooner_date(client, db, today, entered, expected):
    thing = product(client, db)
    stock(
        client,
        thing,
        location_id=PANTRY,
        best_before=str(today + timedelta(entered)),
    )

    move(client, thing, PANTRY, FRIDGE)

    assert lots(db, today) == [(FRIDGE, *expected, 100)]


def test_thawed_flag_carries_over(client, db, today):
    thing = product(client, db)
    stock(client, thing, location_id=FREEZER)

    move(client, thing, FREEZER, FRIDGE)
    move(client, thing, FRIDGE, PANTRY)

    assert db.execute("SELECT thawed FROM pantry.lot_on_hand").fetchone() == (True,)
    assert "check the printed" not in client.get("/review").text
    move(client, thing, PANTRY, FREEZER)
    assert lots(db, today) == [(FREEZER, 1, "default", 100)]


def test_thawing_meat_in_the_pantry_warns_and_leaves_it_undated(client, db, today):
    thing = product(client, db)
    stock(client, thing, location_id=FREEZER)

    page = move(client, thing, FREEZER, PANTRY)

    assert page.url.params["warning"] == "thaw_pantry" and "fridge" in page.text
    assert lots(db, today) == [(PANTRY, None, "none", 100)]
    assert "no date" in client.get("/review").text


@pytest.mark.parametrize("entered,expected", [(None, 3), (1, 1), (50, 3)])
def test_thawed_bread_gets_its_ordinary_time_capped_by_its_date(
    client, db, today, entered, expected
):
    thing = product(client, db, "bread")
    stock(client, thing, location_id=FREEZER)
    if entered is not None:
        correct(client, db, today, entered)

    move(client, thing, FREEZER, PANTRY)

    assert [d for _, d, _, _ in lots(db, today)] == [expected]


def test_one_day_is_seeded_for_exactly_the_perishable_places(db):
    rows = db.execute(
        "SELECT food_category, location_kind, thawed_days FROM pantry.shelf_life"
    ).fetchall()

    assert {d for _, _, d in rows} == {None, 1}
    assert {(c, k) for c, k, d in rows if d} == {
        (c, k) for c, k, _ in rows if c in MUST_CONFIRM and k != "freezer"
    }


@pytest.mark.parametrize(
    "new_category,days", [("white_flour", 180), ("white_sugar", 365)]
)
def test_a_category_change_only_shortens(client, db, today, new_category, days):
    thing = product(client, db, "pasta")
    stock(client, thing, location_id=PANTRY)

    client.post(f"/products/{thing}/category", data={"food_category": new_category})

    assert lots(db, today) == [(PANTRY, days, "default", 100)]


def test_a_category_change_leaves_checked_lots(client, db, today):
    thing = product(client, db, "pasta")
    stock(client, thing, location_id=PANTRY)
    client.post(f"/review/{lot_id(db)}/confirm")

    client.post(f"/products/{thing}/category", data={"food_category": "white_flour"})

    assert lots(db, today) == [(PANTRY, 365, "default", 100)]


@pytest.mark.parametrize(
    "new_category,expected", [("white_flour", (180, "default")), ("poultry", None)]
)
def test_a_category_change_applies_to_thawed_lots(
    client, db, today, new_category, expected
):
    thing = product(client, db, "pasta")
    stock(client, thing, location_id=PANTRY)
    db.execute("UPDATE pantry.stock_lot SET thawed = true")

    client.post(f"/products/{thing}/category", data={"food_category": new_category})

    days, how = expected or (None, "none")
    assert lots(db, today) == [(PANTRY, days, how, 100)]


def test_nothing_is_learned_from_a_thawed_lot(client, db, today):
    thing = product(client, db, "pasta")
    stock(client, thing, location_id=FREEZER)
    move(client, thing, FREEZER, FRIDGE)
    correct(client, db, today, 20)

    stock(client, thing)

    assert lots(db, today)[1] == (FRIDGE, None, "none", 100)


def test_freezer_estimates_stay_out_of_the_queue(client, db):
    stock(client, product(client, db), location_id=FREEZER)

    assert "Nothing to check" in client.get("/review").text


@pytest.mark.parametrize(
    "entered,expected", [(2, (60, "default")), (-1, (-1, "printed"))]
)
def test_freezing_on_arrival_starts_the_frozen_time(
    client, db, today, entered, expected
):
    stock(
        client,
        product(client, db),
        location_id=FREEZER,
        best_before=str(today + timedelta(entered)),
    )

    assert lots(db, today) == [(FREEZER, *expected, 100)]


def test_stock_page_shows_that_an_undated_lot_exists(client, db, today):
    thing = product(client, db, "")
    stock(client, thing)
    stock(client, thing, best_before=str(today + timedelta(9)))

    assert "and some undated" in client.get("/").text


@pytest.mark.parametrize(
    "instant,day",
    [
        (datetime(2026, 7, 1, 23, 30, tzinfo=timezone.utc), date(2026, 7, 2)),
        (datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc), date(2026, 1, 1)),
    ],
)
def test_dates_are_london_dates(app_url, instant, day):
    with psycopg.connect(app_url, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute("SET TIME ZONE 'UTC'")
        assert pomelo_stock.today(conn, instant) == day


def test_nothing_is_learned_from_a_backfilled_lot(client, db, today):
    thing = product(client, db, "jam")
    stock(client, thing, location_id=PANTRY)
    db.execute(
        "UPDATE pantry.stock_lot SET backfilled = true, stocked_on = %s",
        [today - timedelta(200)],
    )

    correct(client, db, today, 7)

    learned = db.execute("SELECT count(*) FROM pantry.expiry_override")
    assert learned.fetchone() == (0,)


def frozen_product(client, db, sold_frozen, category="poultry"):
    thing = product(client, db, category)
    data = {"food_category": category}
    if sold_frozen:
        data["sold_frozen"] = "true"
    client.post(f"/products/{thing}/category", data=data)
    return thing


@pytest.mark.parametrize("sold_frozen", [True, False])
def test_box_starts_as_the_product_says(client, db, sold_frozen):
    frozen_product(client, db, sold_frozen)

    page = client.get("/").text

    assert ('value="true" checked' in page) is sold_frozen
    assert ("data-frozen>" in page) is sold_frozen


@pytest.mark.parametrize("sold_frozen", [True, False])
@pytest.mark.parametrize(
    "ticked,entered,expected",
    [
        (True, 200, (200, "printed")),
        (True, -1, (-1, "printed")),
        (True, None, (60, "default")),
        (False, 200, (60, "default")),
        (False, None, (60, "default")),
    ],
)
def test_tick_box_decides_for_the_lot(
    client, db, today, sold_frozen, ticked, entered, expected
):
    extra = {"location_id": FREEZER}
    if ticked:
        extra["bought_frozen"] = "true"
    if entered is not None:
        extra["best_before"] = str(today + timedelta(entered))

    stock(client, frozen_product(client, db, sold_frozen), **extra)

    assert lots(db, today) == [(FREEZER, *expected, 100)]
    row = db.execute("SELECT bought_frozen FROM pantry.stock_lot").fetchone()
    assert row == (ticked,)


def test_bought_frozen_follows_the_lot_and_still_thaws_in_a_day(client, db, today):
    thing = product(client, db)
    pack = str(today + timedelta(200))
    stock(client, thing, location_id=FREEZER, bought_frozen="true", best_before=pack)

    move(client, thing, FREEZER, FRIDGE)

    assert lots(db, today) == [(FRIDGE, 1, "default", 100)]
    row = db.execute("SELECT bought_frozen FROM pantry.lot_on_hand").fetchone()
    assert row == (True,)


def test_nothing_is_learned_from_a_bought_frozen_pack_date(client, db, today):
    thing = product(client, db, "tender_veg")
    stock(client, thing, location_id=FREEZER, bought_frozen="true")
    correct(client, db, today, 300)

    stock(client, thing, location_id=FREEZER)

    assert lots(db, today)[1] == (FREEZER, 90, "default", 100)


@pytest.mark.parametrize("sold_frozen,days", [(True, 200), (False, 60)])
def test_stock_in_without_a_form_goes_by_the_product(app_url, today, sold_frozen, days):
    """As the receipt path will call it."""
    with psycopg.connect(app_url, row_factory=psycopg.rows.dict_row) as conn:
        item = conn.execute(
            "INSERT INTO pantry.product"
            " (name, unit, default_location_id, food_category, sold_frozen)"
            " VALUES ('Thing', 'g', %s, 'poultry', %s) RETURNING *",
            [FREEZER, sold_frozen],
        ).fetchone()
        place = {"location_id": FREEZER, "kind": "freezer"}
        pomelo_stock.stock_in(conn, item, place, 1, today + timedelta(200))
        lot = conn.execute("SELECT best_before FROM pantry.stock_lot").fetchone()

    assert lot["best_before"] == today + timedelta(days)


@pytest.mark.parametrize(
    "entered,expected",
    [(400, (1, "default")), (None, (1, "default")), (0, (0, "printed"))],
)
def test_frozen_food_put_elsewhere_counts_as_thawed(
    client, db, today, entered, expected
):
    extra = {"location_id": FRIDGE, "bought_frozen": "true"}
    if entered is not None:
        extra["best_before"] = str(today + timedelta(entered))

    page = stock(client, product(client, db, "fish"), **extra)

    assert lots(db, today) == [(FRIDGE, *expected, 100)]
    row = db.execute("SELECT thawed, bought_frozen FROM pantry.stock_lot").fetchone()
    assert row == (True, True)
    assert "warning" not in page.url.params
    assert "use soon" in client.get("/review").text


@pytest.mark.parametrize("category", ["poultry", ""])
def test_freezing_and_thawing_does_not_date_old_food(client, db, today, category):
    thing = product(client, db, category)
    stock(client, thing, location_id=PANTRY)

    move(client, thing, PANTRY, FREEZER)
    move(client, thing, FREEZER, FRIDGE)

    assert lots(db, today) == [(FRIDGE, None, "none", 100)]
    assert "no date" in client.get("/review").text


@pytest.mark.parametrize("category", ["milk", ""])
def test_undated_bought_frozen_perishable_stays_undated(client, db, today, category):
    thing = product(client, db, category)
    stock(client, thing, location_id=FREEZER, bought_frozen="true")

    move(client, thing, FREEZER, FRIDGE)

    assert lots(db, today) == [(FRIDGE, None, "none", 100)]


@pytest.mark.parametrize("category", ["pasta", "milk"])
def test_typed_date_is_kept_without_a_freezer_figure(client, db, today, category):
    stock(
        client,
        product(client, db, category),
        location_id=FREEZER,
        best_before=str(today + timedelta(9)),
    )

    assert lots(db, today) == [(FREEZER, 9, "printed", 100)]


def test_a_newly_dated_lot_is_not_confirmed(client, db, today):
    thing = product(client, db)
    stock(client, thing, location_id=PANTRY, best_before=str(today + timedelta(9)))
    client.post(f"/review/{lot_id(db)}/confirm")

    move(client, thing, PANTRY, FRIDGE)

    assert lots(db, today) == [(FRIDGE, 1, "default", 100)]
    assert "check the printed use-by date" in client.get("/review").text


@pytest.mark.parametrize("sold_frozen", [True, False])
@pytest.mark.parametrize("box_for", ["", "999"])
def test_box_drawn_for_another_product_is_ignored(client, db, sold_frozen, box_for):
    thing = frozen_product(client, db, sold_frozen)
    ticked = {} if sold_frozen else {"bought_frozen": "true"}

    stock(client, thing, location_id=FREEZER, box_for=box_for, **ticked)

    row = db.execute("SELECT bought_frozen FROM pantry.stock_lot").fetchone()
    assert row == (sold_frozen,)
    page = client.get("/").text
    assert f'name="box_for" value="{thing}"' in page


def test_category_change_dates_a_lot_still_being_written(
    client, db, today, app_url, empty_url
):
    """A writer that did not lock the product holds only the foreign key's lock,
    which an UPDATE passes. The route's FOR UPDATE makes it wait and see the lot."""
    thing = product(client, db, "pasta")
    waiting = (
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )

    with (
        ThreadPoolExecutor(1) as pool,
        psycopg.connect(empty_url, autocommit=True) as watcher,
    ):
        with psycopg.connect(app_url) as writer:
            lot = writer.execute(
                "INSERT INTO pantry.stock_lot"
                " (product_id, location_id, stocked_on, best_before, date_provenance)"
                " VALUES (%s, %s, %s, %s, 'default') RETURNING stock_lot_id",
                [thing, PANTRY, today, today + timedelta(365)],
            ).fetchone()[0]
            writer.execute(
                "INSERT INTO pantry.stock_movement"
                " (stock_lot_id, product_id, location_id, kind, quantity)"
                " VALUES (%s, %s, %s, 'in', 100)",
                [lot, thing, PANTRY],
            )
            setting = pool.submit(
                client.post,
                f"/products/{thing}/category",
                data={"food_category": "white_flour"},
            )
            deadline = time.monotonic() + 4
            while not setting.done() and not watcher.execute(waiting).fetchone()[0]:
                assert time.monotonic() < deadline, "neither finished nor blocked"
                time.sleep(0.02)
        setting.result()

    assert lots(db, today) == [(PANTRY, 180, "default", 100)]


@pytest.mark.parametrize("arrival", ["moved", "added"])
@pytest.mark.parametrize("category", ["poultry", "pasta"])
def test_food_frozen_undated_stays_undated(client, db, today, arrival, category):
    thing = product(client, db, "")
    if arrival == "moved":
        stock(client, thing, location_id=PANTRY)
        move(client, thing, PANTRY, FREEZER)
    else:
        stock(client, thing, location_id=FREEZER)

    # the pantry has a figure for pasta, which the lot must not get
    client.post(f"/products/{thing}/category", data={"food_category": category})
    assert lots(db, today) == [(FREEZER, None, "none", 100)]

    # confirming works only for food that is not perishable, and lapses on thawing
    client.post(f"/review/{lot_id(db)}/confirm")
    move(client, thing, FREEZER, PANTRY)

    assert lots(db, today) == [(PANTRY, None, "none", 100)]
    assert "no date" in client.get("/review").text


@pytest.mark.parametrize("category", ["pasta", "milk"])
def test_moving_to_a_freezer_without_a_figure_keeps_the_date(
    client, db, today, category
):
    thing = product(client, db, category)
    stock(client, thing, best_before=str(today + timedelta(9)))

    page = move(client, thing, FRIDGE, FREEZER)

    assert lots(db, today) == [(FREEZER, 9, "printed", 100)]
    warned = page.url.params.get("warning")
    assert warned == ("not_recommended" if category == "milk" else None)


def test_thawed_cheese_gets_a_day_not_its_fridge_time(client, db, today):
    thing = product(client, db, "hard_cheese")
    stock(client, thing, location_id=FREEZER)

    move(client, thing, FREEZER, FRIDGE)

    assert lots(db, today) == [(FRIDGE, 1, "default", 100)]


@pytest.mark.parametrize("entered,expected", [(30, (30, "printed")), (None, None)])
def test_thawed_food_that_keeps_keeps_its_date_without_a_figure(
    client, db, today, entered, expected
):
    # bread has no fridge figure
    thing = product(client, db, "bread")
    stock(client, thing, location_id=FREEZER, bought_frozen="true")
    if entered is None:
        db.execute(
            "UPDATE pantry.stock_lot SET best_before = NULL, date_provenance = 'none'"
        )
    else:
        correct(client, db, today, entered)

    move(client, thing, FREEZER, FRIDGE)

    days, how = expected or (None, "none")
    assert lots(db, today) == [(FRIDGE, days, how, 100)]
    assert ("no date" in client.get("/review").text) is (expected is None)


@pytest.mark.parametrize(
    "category,expected", [("bread", (30, "printed")), ("", (None, "none"))]
)
def test_bought_frozen_food_put_in_the_fridge_without_a_figure(
    client, db, today, category, expected
):
    stock(
        client,
        product(client, db, category),
        bought_frozen="true",
        best_before=str(today + timedelta(30)),
    )

    assert lots(db, today) == [(FRIDGE, *expected, 100)]


def test_setting_the_same_category_changes_no_date(client, db, today):
    thing = product(client, db)
    stock(client, thing, location_id=PANTRY)  # no figure: no date
    stock(client, thing)
    db.execute(
        "UPDATE pantry.stock_lot SET best_before = best_before - 9"
        " WHERE best_before IS NOT NULL"
    )

    client.post(
        f"/products/{thing}/category",
        data={"food_category": "poultry", "sold_frozen": "true"},
    )
    assert lots(db, today)[1] == (FRIDGE, -8, "default", 100)
    client.post(f"/products/{thing}/category", data={"food_category": "pasta"})

    assert lots(db, today)[1] == (FRIDGE, -8, "default", 100)
    assert "past its date" in client.get("/review").text


def test_a_removed_date_is_not_passed_when_dated_again(client, db, today):
    thing = product(client, db)
    stock(client, thing)  # one day
    client.post(f"/products/{thing}/category", data={"food_category": "eggs"})
    db.execute(
        "UPDATE pantry.stock_lot SET best_before = NULL, date_provenance = 'none',"
        " removed_date = best_before"
    )

    client.post(f"/products/{thing}/category", data={"food_category": "pasta"})

    assert lots(db, today) == [(FRIDGE, None, "none", 100)]
    move(client, thing, FRIDGE, PANTRY)
    assert lots(db, today) == [(PANTRY, 1, "default", 100)]


def test_a_learned_span_does_not_apply_to_thawed_food(client, db, today):
    thing = product(client, db, "tender_veg")  # fridge 3 days
    stock(client, thing)
    correct(client, db, today, 10)  # learned for the fridge
    stock(client, thing, "consume")
    stock(client, thing, location_id=FREEZER)

    move(client, thing, FREEZER, FRIDGE)

    assert lots(db, today) == [(FRIDGE, 3, "default", 100)]


def test_freezing_does_not_revive_a_removed_date_that_has_passed(client, db, today):
    thing = product(client, db, "bread")
    stock(client, thing)
    db.execute(
        "UPDATE pantry.stock_lot SET best_before = NULL, date_provenance = 'none',"
        " removed_date = %s",
        [today - timedelta(2)],
    )

    move(client, thing, FRIDGE, FREEZER)

    assert [(at, days) for at, days, *_ in lots(db, today)] == [(FREEZER, -2)]
