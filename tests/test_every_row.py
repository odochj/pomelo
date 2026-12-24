"""Every row of the table against the code: each starting state meets each event
once. The review queue must match the row's Queued column, and the safety rules
must hold whichever row applied."""

from datetime import timedelta
from itertools import product

import psycopg
from psycopg.rows import dict_row

from pomelo import rules, stock
from pomelo.rules import MUST_CONFIRM, needs_date

CATEGORIES = [None, "poultry", "milk", "pasta", "bread", "hard_cheese"]
# best_before in days from today, and its provenance
DATES = [None] + [(d, p) for d in (-2, 0, 3, 5) for p in ("default", "printed")]
# undated lots that had a date once: that date, in days from today
DATES += [(-2, "removed"), (5, "removed")]
SOON = 3
FLAGS = [None, "thawed", "bought_frozen", "frozen_undated", "confirmed_at"]


def expected(queued, lot, before):
    """What the Queued column says the queue should ask about this lot."""
    must = lot["food_category"] in MUST_CONFIRM
    unchecked = lot["confirmed_at"] is None
    undated = lot["best_before"] is None
    waiting = undated and (needs_date(lot["food_category"]) or unchecked)
    never_frozen = lot["kind"] != "freezer" and not lot["thawed"]
    estimate = lot["date_provenance"] in ("default", "learned")
    if queued == rules.BY_DATE:
        assert not undated, lot
        return None
    if queued == rules.CHECK:
        return "check" if must and unchecked else None
    if queued == rules.CHECK_IF:
        return "check" if must and unchecked and estimate and never_frozen else None
    if queued == rules.UNTIL_DATED:
        assert undated, lot
        return "undated" if waiting else None
    if queued == rules.BY_STATE:
        return "undated" if waiting else None
    assert queued == rules.AS_BEFORE, queued
    return before


class Harness:
    def __init__(self, conn, monkeypatch):
        self.conn, self.rule = conn, None
        self.today = stock.today(conn)
        self.seen = set()
        self.by_date = set()  # listings met on "by date only" rows
        decide = rules.decide

        def spy(facts):
            self.rule = decide(facts)
            self.seen.add(self.rule.id)
            return self.rule

        monkeypatch.setattr(rules, "decide", spy)
        conn.execute(
            "INSERT INTO pantry.location (name, kind)"
            " VALUES ('Second freezer', 'freezer')"
        )
        self.places = conn.execute(
            "SELECT * FROM pantry.location ORDER BY location_id"
        ).fetchall()

    def product(self, category):
        return self.conn.execute(
            "INSERT INTO pantry.product"
            " (name, unit, default_location_id, food_category)"
            " VALUES ('thing', 'g', 1, %s) RETURNING *",
            [category],
        ).fetchone()

    def lot(self, lot_id=None):
        return self.conn.execute(
            "SELECT s.*, l.kind, p.food_category FROM pantry.lot_on_hand s"
            "  JOIN pantry.location l USING (location_id)"
            "  JOIN pantry.product p USING (product_id)"
            " WHERE s.stock_lot_id = coalesce(%s, s.stock_lot_id)"
            " ORDER BY s.stock_lot_id DESC LIMIT 1",
            [lot_id],
        ).fetchone()

    def asked(self, lot_id):
        for row in stock.review_queue(self.conn, SOON):
            if row["stock_lot_id"] == lot_id:
                if "check the printed use-by date" in row["reasons"]:
                    return "check"
                if {"no date", "not recommended here"} & set(row["reasons"]):
                    return "undated"
        return None

    def date_listing(self, lot_id):
        for row in stock.review_queue(self.conn, SOON):
            if row["stock_lot_id"] == lot_id:
                return [r for r in row["reasons"] if r in ("past its date", "use soon")]
        return []

    def existing(self, category, place, date, flag):
        item = self.product(category)
        days, provenance = date or (None, "none")
        removed = None
        if provenance == "removed":
            removed = self.today + timedelta(days)
            days, provenance = None, "none"
        flags = {"thawed": False, "bought_frozen": False, "frozen_undated": False}
        flags["confirmed_at"] = None
        if flag:
            flags[flag] = self.today if flag == "confirmed_at" else True
        lot = stock._open_lot(
            self.conn,
            product_id=item["product_id"],
            location_id=place["location_id"],
            stocked_on=self.today,
            best_before=None if days is None else self.today + timedelta(days),
            date_provenance=provenance,
            removed_date=removed,
            **flags,
        )
        stock.record(self.conn, lot, "in", 1)
        return item, self.lot(lot["stock_lot_id"])

    def check_queue(self, lot, before):
        want = expected(self.rule.queued, lot, before)
        assert self.asked(lot["stock_lot_id"]) == want, (self.rule.id, lot)
        best, listed = lot["best_before"], []
        if best and best < self.today:
            listed = ["past its date"]
        elif best and best <= self.today + timedelta(SOON):
            listed = ["use soon"]
        got = self.date_listing(lot["stock_lot_id"])
        assert got == listed, (self.rule.id, lot)
        if self.rule.queued == rules.BY_DATE:
            self.by_date.add(tuple(got))

    def check_safety(self, event, old, new):
        was, now = old["best_before"], new["best_before"]
        where = self.rule.id, old, new
        if was is None:
            removed = old["removed_date"]
            if removed and now is None:
                assert new["removed_date"] == removed, where
            elif removed and not (self.rule.id == "M6" and removed >= self.today):
                assert now <= removed, where  # no later than the date taken away
            unknown = old["frozen_undated"] or old["thawed"]
            if event == "move":
                if needs_date(old["food_category"]) or old["frozen_undated"]:
                    assert now is None, where
            elif new["food_category"] in MUST_CONFIRM or unknown:
                assert now is None, where
            return
        if was < self.today:
            assert now == was, where  # nothing automatic touches a past date
        elif now is None:
            assert new["removed_date"] == was, where
        elif self.rule.id != "M6":
            assert now <= was, where
        if self.rule.event == "thaw" and now and was >= self.today:
            row = self.conn.execute(
                "SELECT coalesce(thawed_days, days) AS d FROM pantry.shelf_life"
                " WHERE food_category = %s AND location_kind = %s",
                [new["food_category"], new["kind"]],
            ).fetchone()
            if row and row["d"]:
                assert now <= self.today + timedelta(row["d"]), where
            else:
                assert not needs_date(new["food_category"]), where

    # one event each

    def move(self, item, lot, target):
        source = next(p for p in self.places if p["location_id"] == lot["location_id"])
        before = self.asked(lot["stock_lot_id"])
        stock.move(self.conn, item, source, target, [(lot, 1)])
        new = self.lot()
        self.check_safety("move", lot, new)
        self.check_queue(new, before)

    def recategorise(self, item, lot, category):
        before = self.asked(lot["stock_lot_id"])
        previous, item["food_category"] = item["food_category"], category
        self.conn.execute(
            "UPDATE pantry.product SET food_category = %s WHERE product_id = %s",
            [category, item["product_id"]],
        )
        self.rule = None
        stock.redate(self.conn, item, previous)
        new = self.lot(lot["stock_lot_id"])
        if previous == category:
            assert self.rule is None and new == lot
            return
        self.check_safety("recategorise", lot, new)
        self.check_queue(new, before)

    def confirm(self, item, lot):
        before = self.asked(lot["stock_lot_id"])
        stock.confirm(self.conn, item, lot)
        self.check_queue(self.lot(lot["stock_lot_id"]), before)

    def correct(self, item, lot):
        stock.correct(self.conn, lot, self.today + timedelta(9))
        self.check_queue(self.lot(lot["stock_lot_id"]), None)

    def add(self, category, place, days, frozen):
        item = self.product(category)
        entered = None if days is None else self.today + timedelta(days)
        stock.stock_in(self.conn, item, place, 1, entered, frozen)
        new = self.lot()
        self.check_queue(new, None)
        if (
            place["kind"] == "freezer"
            and new["best_before"] is None
            and needs_date(category)
            and not frozen
        ):
            assert new["frozen_undated"], new


def test_every_row_matches_the_code_and_is_safe(app_url, monkeypatch):
    with psycopg.connect(app_url, row_factory=dict_row) as conn:
        world = Harness(conn, monkeypatch)

        def case(act):
            with conn.transaction(force_rollback=True):
                act()

        for category, place in product(CATEGORIES, world.places[:3]):
            for days, frozen in product([None, -2, 0, 3, 5], [False, True]):
                case(lambda: world.add(category, place, days, frozen))
            for date, flag in product(DATES, FLAGS):
                state = category, place, date, flag
                for target in world.places:
                    if target != place:
                        case(lambda: world.move(*world.existing(*state), target))
                for new in [None, "poultry", "pasta", "bread", "milk"]:
                    case(lambda: world.recategorise(*world.existing(*state), new))
                case(lambda: world.confirm(*world.existing(*state)))
                case(lambda: world.correct(*world.existing(*state)))

    assert world.seen == {rule.id for rule in rules.RULES}
    assert world.by_date == {(), ("past its date",), ("use soon",)}
