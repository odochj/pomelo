"""Random sequences of events on random products and places, against the rules
that must hold whatever the order."""

from datetime import timedelta
from decimal import Decimal

import psycopg
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from psycopg.rows import dict_row

from home_api import stock
from home_api.rules import MUST_CONFIRM, needs_date

# perishable, uncategorised and keeping food in about equal measure
CATEGORIES = [None, None, "poultry", "fish", "hard_cheese", "hard_cheese", "milk"]
CATEGORIES += ["pasta", "pasta", "bread", "tender_veg", "ice_cream", "eggs"]
OFFSETS = st.none() | st.integers(-3, 90) | st.just(400)
EVENTS = ["add", "add", "move", "move", "move", "move", "move", "use", "recategorise"]
EVENTS += ["recategorise", "correct", "correct", "confirm", "age"]


class World:
    def __init__(self, conn, data):
        self.conn, self.draw = conn, data.draw
        self.today = stock.today(conn)
        self.held = {}  # (product_id, location_id) -> quantity that should be there
        # perishable lots seen undated in a freezer, and the lots moved out of them:
        # tracked here, not read from the flag the code sets
        self.unknown = set()
        self.last = {}  # lot -> the last date it had, kept when the date goes
        conn.execute(
            "INSERT INTO pantry.location (name, kind)"
            " VALUES ('Second freezer', 'freezer')"
        )
        # half the picks of a place are a freezer
        self.places = conn.execute(
            "SELECT * FROM pantry.location ORDER BY location_id"
        ).fetchall()
        for n in range(2):
            conn.execute(
                "INSERT INTO pantry.product"
                " (name, unit, default_location_id, food_category, sold_frozen)"
                " VALUES (%s, 'g', 1, %s, %s)",
                [
                    f"thing {n}",
                    self.pick(CATEGORIES),
                    self.pick([False, True]),
                ],
            )

    def pick(self, options):
        return self.draw(st.sampled_from(options))

    def products(self):
        return self.conn.execute(
            "SELECT * FROM pantry.product ORDER BY product_id"
        ).fetchall()

    def lots(self):
        rows = self.conn.execute(
            "SELECT s.*, l.kind, p.food_category FROM pantry.lot_on_hand s"
            "  JOIN pantry.location l USING (location_id)"
            "  JOIN pantry.product p USING (product_id)"
            " ORDER BY s.stock_lot_id"
        ).fetchall()
        return {row["stock_lot_id"]: row for row in rows}

    def place(self, location_id):
        return next(p for p in self.places if p["location_id"] == location_id)

    def any_place(self, but=None):
        places = [p for p in self.places if p != but]
        freezers = [p for p in places if p["kind"] == "freezer"]
        return self.pick(freezers if freezers and self.pick([True, False]) else places)

    def figure(self, category, kind):
        return self.conn.execute(
            "SELECT days, coalesce(thawed_days, days) AS thawed"
            "  FROM pantry.shelf_life"
            " WHERE food_category = %s AND location_kind = %s",
            [category, kind],
        ).fetchone() or {"days": None, "thawed": None}

    def change(self, product_id, location_id, amount):
        key = product_id, location_id
        self.held[key] = self.held.get(key, 0) + amount

    # events

    def add(self):
        product, place = self.pick(self.products()), self.any_place()
        offset = self.draw(OFFSETS)
        entered = None if offset is None else self.today + timedelta(offset)
        frozen = self.pick([None, False, True])
        before = self.lots()
        stock.stock_in(self.conn, product, place, Decimal(4), entered, frozen)
        self.change(product["product_id"], place["location_id"], 4)

        (lot,) = [v for k, v in self.lots().items() if k not in before]
        self.note_unknown(lot)
        if entered and lot["best_before"] is None:
            self.last[lot["stock_lot_id"]] = entered
        if lot["thawed"] and lot["best_before"] and lot["best_before"] >= self.today:
            self.check_thawed(lot, entered)

    def note_unknown(self, lot):
        if (
            lot["kind"] == "freezer"
            and lot["best_before"] is None
            and needs_date(lot["food_category"])
            and not lot["bought_frozen"]
        ):
            self.unknown.add(lot["stock_lot_id"])

    def check_thawed(self, lot, previous):
        """Never more than the thawed shelf life, nor than the date it had. With no
        figure, only food that keeps still has a date: the one it had."""
        days = self.figure(lot["food_category"], lot["kind"])["thawed"]
        if days is None:
            assert not needs_date(lot["food_category"]), lot
            assert lot["best_before"] == previous, lot
            return
        assert lot["best_before"] <= self.today + timedelta(days), lot
        assert previous is None or lot["best_before"] <= previous, lot

    def move(self, lot):
        product = next(
            p for p in self.products() if p["product_id"] == lot["product_id"]
        )
        source = self.place(lot["location_id"])
        target = self.any_place(but=source)
        amount = Decimal(self.draw(st.integers(1, int(lot["quantity"]))))
        before = self.lots()
        # one lot at a time, so the new lot's origin is known
        stock.move(self.conn, product, source, target, [(lot, amount)])
        self.change(lot["product_id"], source["location_id"], -amount)
        self.change(lot["product_id"], target["location_id"], amount)

        (new,) = [v for k, v in self.lots().items() if k not in before]
        if lot["stock_lot_id"] in self.unknown:
            self.unknown.add(new["stock_lot_id"])
        self.note_unknown(new)
        freezing = source["kind"] != "freezer" and target["kind"] == "freezer"
        if lot["stock_lot_id"] in self.last:
            self.last[new["stock_lot_id"]] = self.last[lot["stock_lot_id"]]
        self.check_redated(lot, new, freezing)
        old_date, date = lot["best_before"], new["best_before"]
        if old_date is None:
            if needs_date(lot["food_category"]) or lot["frozen_undated"]:
                assert date is None, (lot, new)
            return
        thawing = source["kind"] == "freezer" and target["kind"] != "freezer"
        if thawing and old_date >= self.today and date is not None:
            self.check_thawed(new, old_date)
        elif date != old_date:
            freezing = source["kind"] != "freezer" and target["kind"] == "freezer"
            if date is None:
                assert thawing, (lot, new)  # only thawing may remove a date
            elif date > old_date:
                # the one extension: freezing food that is in date and not thawed
                assert freezing and not lot["thawed"], (lot, new)
                assert old_date >= self.today, (lot, new)
        if date and date > old_date:
            assert target["kind"] == "freezer", (lot, new)

    def check_redated(self, old, new, freezing=False):
        """A date taken away and given again never passes the one it replaces,
        except by freezing food still within it."""
        last = self.last.get(new["stock_lot_id"])
        if old["best_before"] or not new["best_before"] or last is None:
            return
        if not (freezing and last >= self.today):
            assert new["best_before"] <= last, (last, old, new)

    def use(self, lot):
        """Consume or discard, across lots as the app does."""
        key = lot["product_id"], lot["location_id"]
        amount = Decimal(self.draw(st.integers(1, int(self.held[key]))))
        kind = self.pick(["consume", "discard"])
        for part, quantity in stock.take(self.conn, *key, amount):
            stock.record(self.conn, part, kind, -quantity)
        self.change(lot["product_id"], lot["location_id"], -amount)

    def recategorise(self, lot):
        product = self.pick(self.products())
        if self.pick([True, False]):  # often the product just touched
            product = next(
                p for p in self.products() if p["product_id"] == lot["product_id"]
            )
        previous = product["food_category"]
        product["food_category"] = self.pick(CATEGORIES)
        self.conn.execute(
            "UPDATE pantry.product SET food_category = %s WHERE product_id = %s",
            [product["food_category"], product["product_id"]],
        )
        before = self.lots()
        stock.redate(self.conn, product, previous)

        perishable = product["food_category"] in MUST_CONFIRM
        for key, new in self.lots().items():
            was = before[key]
            old = was["best_before"]
            # the category is the person's word, but not on the age of meat or dairy
            if old is None and (perishable or was["frozen_undated"] or was["thawed"]):
                assert new["best_before"] is None, (was, new)
            if old is not None and new["best_before"] is not None:
                assert new["best_before"] <= old, (before[key], new)
            if old is not None and old < self.today:
                assert new["best_before"] == old, (was, new)
            self.check_redated(was, new)

    def correct(self, lot):
        entered = self.today + timedelta(self.pick([-1, 5, 400]))
        stock.correct(self.conn, lot, entered)
        self.last[lot["stock_lot_id"]] = entered
        self.unknown.discard(lot["stock_lot_id"])

    def confirm(self, lot):
        product = next(
            p for p in self.products() if p["product_id"] == lot["product_id"]
        )
        stock.confirm(self.conn, product, lot)
        assert self.lots()[lot["stock_lot_id"]]["best_before"] == lot["best_before"]

    def age(self):
        """Time passes: every date moves closer."""
        days = self.pick([1, 4, 30])
        self.conn.execute(
            "UPDATE pantry.stock_lot SET stocked_on = stocked_on - %s,"
            " best_before = best_before - %s, removed_date = removed_date - %s",
            [days, days, days],
        )
        self.last = {k: v - timedelta(days) for k, v in self.last.items()}

    def check(self):
        lots = self.lots()
        for key, lot in lots.items():
            if lot["best_before"]:
                self.last[key] = lot["best_before"]
            if key in self.unknown:
                # whatever it is later called, only a person dates it
                assert lot["best_before"] is None, lot
        held = {}
        for lot in lots.values():
            key = lot["product_id"], lot["location_id"]
            held[key] = held.get(key, 0) + lot["quantity"]
        assert held == {k: v for k, v in self.held.items() if v}
        negative = self.conn.execute(
            "SELECT stock_lot_id FROM pantry.stock_movement"
            " GROUP BY stock_lot_id HAVING sum(quantity) < 0"
        ).fetchall()
        assert negative == []
        view = self.conn.execute("SELECT * FROM pantry.stock_on_hand").fetchall()
        assert {
            (r["product_id"], r["location_id"]): r["quantity"] for r in view
        } == held

        # a learned figure never lengthens a perishable category
        for lot in lots.values():
            category = lot["food_category"]
            if (
                category in MUST_CONFIRM
                and lot["date_provenance"] == "learned"
                and lot["confirmed_at"] is None
            ):
                kind = "freezer" if lot["kind"] == "freezer" else "fridge"
                days = self.figure(category, kind)["days"]
                assert lot["best_before"] <= self.today + timedelta(days), lot


@settings(
    max_examples=400,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(data=st.data())
def test_invariants_hold_over_random_events(app_url, data):
    with psycopg.connect(app_url, row_factory=dict_row) as conn:
        world = World(conn, data)
        world.add()
        for _ in range(data.draw(st.integers(1, 20))):
            event = world.pick(EVENTS)
            if event in ("add", "age"):
                getattr(world, event)()
            elif lots := list(world.lots().values()):
                # often the lot just touched, so histories build up on one
                lot = lots[-1] if world.pick([True, False]) else world.pick(lots)
                getattr(world, event)(lot)
            world.check()
        conn.rollback()  # each example starts from the same database
