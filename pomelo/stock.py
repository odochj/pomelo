"""Lots of stock and their dates (code SPEC 5.5). Tables only, no AI.

The rules are the decision table in rules.py; this module gathers the facts and
carries out the result. Every function runs inside the caller's transaction. The
caller locks the product row first, so two writers cannot take the same stock.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from pomelo import rules
from pomelo.rules import MUST_CONFIRM, needs_date

# the columns of a lot that describe its date
DATE_KEYS = ("best_before", "date_provenance", "shelf_category", "shelf_kind")
NO_DATE = dict.fromkeys(DATE_KEYS) | {"date_provenance": "none"}


def today(conn, at: datetime | None = None) -> date:
    """The date in London, whatever zone the server or session is in."""
    return conn.execute(
        "SELECT (coalesce(%s, now()) AT TIME ZONE 'Europe/London')::date AS d", [at]
    ).fetchone()["d"]


def figure(
    conn, product: dict, kind: str, day: date, thawed: bool = False
) -> tuple[dict, str]:
    """The date columns counted from `day` for this product in this kind of place,
    and whether there is a figure: yes, no or not recommended. A thawed figure is
    the row's thawed_days, or its ordinary days; nothing learned applies to it."""
    category = product["food_category"]
    row = conn.execute(
        "SELECT days, thawed_days, recommended FROM pantry.shelf_life"
        " WHERE food_category = %s AND location_kind = %s",
        [category, kind],
    ).fetchone()
    used = {"shelf_category": category, "shelf_kind": kind}
    if row and not row["recommended"]:
        return NO_DATE | used, "not recommended"
    days = row and ((thawed and row["thawed_days"]) or row["days"])
    provenance = "default"
    # food that may be perishable gets no date from a learned span alone
    if not thawed and (row or not needs_date(category)):
        learned = conn.execute(
            "SELECT days FROM pantry.expiry_override"
            " WHERE product_id = %s AND location_kind = %s",
            [product["product_id"], kind],
        ).fetchone()
        # for must-confirm food a learned figure may only shorten the default
        if learned and not (category in MUST_CONFIRM and days < learned["days"]):
            days, provenance, used = learned["days"], "learned", {}
    if days is None:
        return dict(NO_DATE), "no"
    dated = {"best_before": day + timedelta(days), "date_provenance": provenance}
    return NO_DATE | used | dated, "yes"


def apply(result: str, old: dict, new: dict) -> dict:
    """The date columns a table result gives, from the old and the figure's."""
    if result in (rules.KEEP, rules.ENTERED):
        return old
    if result == rules.FIGURE:
        return new
    if result == rules.SOONER:
        sooner = old["best_before"] and old["best_before"] <= new["best_before"]
        return old if sooner else new
    # undated; keep the reference that says "not recommended"
    return new if new["best_before"] is None else NO_DATE


def keep_within(
    dated: dict, old: dict, removed: date | None, now: date, freezing: bool
) -> tuple[dict, date | None]:
    """A date taken away is remembered. A later automatic date may not pass it,
    except by freezing food that was still within it. Returns the date columns and
    the date to remember, if the lot ends up undated."""
    if dated["best_before"] is None:
        return dated, old["best_before"] or removed
    extending = freezing and removed is not None and removed >= now
    if removed and old["best_before"] is None and not extending:
        dated = dated | {"best_before": min(dated["best_before"], removed)}
    return dated, None


def record(conn, lot: dict, kind: str, quantity: Decimal, meal: int = None) -> None:
    row = {key: lot[key] for key in ("stock_lot_id", "product_id", "location_id")}
    row |= {"kind": kind, "quantity": quantity}
    # the column exists only once the recipe tables do
    if meal is not None:
        row["meal_id"] = meal
    conn.execute(
        f"INSERT INTO pantry.stock_movement ({', '.join(row)})"
        f" VALUES ({', '.join(['%s'] * len(row))})",
        list(row.values()),
    )


def _open_lot(conn, **columns) -> dict:
    # the column names come from this module, never from a request
    names = ", ".join(columns)
    marks = ", ".join(["%s"] * len(columns))
    return conn.execute(
        f"INSERT INTO pantry.stock_lot ({names}) VALUES ({marks}) RETURNING *",
        list(columns.values()),
    ).fetchone()


def stock_in(
    conn,
    product: dict,
    place: dict,
    quantity: Decimal,
    best_before: date | None = None,
    bought_frozen: bool | None = None,
) -> str | None:
    """Add a lot, and return a warning code or None. A bought_frozen of None takes
    the product's sold_frozen."""
    if bought_frozen is None:
        bought_frozen = product["sold_frozen"]
    freezer = place["kind"] == "freezer"
    thawed = bought_frozen and not freezer
    stocked_on = today(conn)
    new, status = figure(conn, product, place["kind"], stocked_on, thawed)
    typed = NO_DATE
    if best_before:
        typed = NO_DATE | {"best_before": best_before, "date_provenance": "printed"}
    facts = rules.Facts(
        "add",
        dated=bool(best_before),
        past=bool(best_before) and best_before < stocked_on,
        bought_frozen=bought_frozen,
        perishable=needs_date(product["food_category"]),
        into="freezer" if freezer else "shelf",
        figure=status,
    )
    result = rules.decide(facts).result
    dated = apply(result, typed, new)
    lot = _open_lot(
        conn,
        product_id=product["product_id"],
        location_id=place["location_id"],
        stocked_on=stocked_on,
        bought_frozen=bought_frozen and (freezer or thawed),
        thawed=thawed,
        frozen_undated=_of_unknown_age(dated, place, facts),
        removed_date=None if dated["best_before"] else best_before,
        **dated,
    )
    record(conn, lot, "in", quantity)
    if thawed and place["kind"] == "pantry":
        return "thaw_pantry"
    return "not_recommended" if status == "not recommended" else None


def _of_unknown_age(dated: dict, place: dict, facts: rules.Facts) -> bool:
    """Possibly perishable food going into a freezer undated, unless bought so."""
    return (
        place["kind"] == "freezer"
        and dated["best_before"] is None
        and facts.perishable
        and not facts.bought_frozen
    )


def take(conn, product_id: int, location_id: int, amount: Decimal):
    """(lot, quantity) pairs covering the amount, or None. Undated lots go first,
    as they are likely the oldest, then the soonest date."""
    lots = conn.execute(
        "SELECT * FROM pantry.lot_on_hand WHERE product_id = %s AND location_id = %s"
        " ORDER BY best_before NULLS FIRST, stocked_on, stock_lot_id",
        [product_id, location_id],
    ).fetchall()
    if sum(lot["quantity"] for lot in lots) < amount:
        return None
    taken = []
    for lot in lots:
        part = min(lot["quantity"], amount)
        if part:
            taken.append((lot, part))
            amount -= part
    return taken


def _facts(event: str, lot: dict, product: dict, now: date, **more) -> rules.Facts:
    more.setdefault("perishable", needs_date(product["food_category"]))
    return rules.Facts(
        event,
        dated=lot["best_before"] is not None,
        past=lot["best_before"] is not None and lot["best_before"] < now,
        bought_frozen=lot["bought_frozen"],
        frozen_undated=lot["frozen_undated"],
        thawed=lot["thawed"],
        estimate=lot["date_provenance"] in ("default", "learned"),
        confirmed=lot["confirmed_at"] is not None,
        **more,
    )


def move(conn, product: dict, source: dict, target: dict, taken: list) -> str | None:
    """Move what take() chose. Each part becomes a lot in the target, dated by the
    table. Returns a warning code, or None."""
    now = today(conn)
    thawing = source["kind"] == "freezer" and target["kind"] != "freezer"
    if source["kind"] == target["kind"]:
        into = "same"
    else:
        into = "freezer" if target["kind"] == "freezer" else "shelf"
    new, status = figure(conn, product, target["kind"], now, thawing)
    for lot, quantity in taken:
        facts = _facts(
            "thaw" if thawing else "move",
            lot,
            product,
            now,
            into=into,
            figure=status,
        )
        old = {key: lot[key] for key in DATE_KEYS}
        result = rules.decide(facts).result
        dated, removed = keep_within(
            apply(result, old, new),
            old,
            lot["removed_date"],
            now,
            freezing=into == "freezer" and result == rules.FIGURE,
        )
        # with its date unchanged, the food is still as old as it was
        kept = all(dated[k] == old[k] for k in ("best_before", "date_provenance"))
        record(conn, lot, "move", -quantity)
        moved = _open_lot(
            conn,
            product_id=product["product_id"],
            location_id=target["location_id"],
            stocked_on=lot["stocked_on"] if kept else now,
            backfilled=lot["backfilled"] and kept,
            thawed=lot["thawed"] or thawing,
            bought_frozen=lot["bought_frozen"],
            frozen_undated=lot["frozen_undated"]
            or _of_unknown_age(dated, target, facts),
            # thawed and still undated goes back in the queue
            confirmed_at=lot["confirmed_at"]
            if kept and not (thawing and dated["best_before"] is None)
            else None,
            removed_date=removed,
            **dated,
        )
        record(conn, moved, "move", quantity)
    if thawing and target["kind"] == "pantry":
        return "thaw_pantry"
    return "not_recommended" if status == "not recommended" else None


def _set_date(conn, lot: dict, dated: dict, removed: date | None = None) -> None:
    conn.execute(
        "UPDATE pantry.stock_lot SET best_before = %s, date_provenance = %s,"
        " shelf_category = %s, shelf_kind = %s, removed_date = %s"
        " WHERE stock_lot_id = %s",
        [dated[key] for key in DATE_KEYS] + [removed, lot["stock_lot_id"]],
    )


def redate(conn, product: dict, previous_category: str | None) -> None:
    """Apply a change of category to the product's lots."""
    if product["food_category"] == previous_category:
        return
    now = today(conn)
    either = needs_date(previous_category) or needs_date(product["food_category"])
    for lot in conn.execute(
        "SELECT s.*, l.kind FROM pantry.lot_on_hand s"
        "  JOIN pantry.location l USING (location_id) WHERE s.product_id = %s",
        [product["product_id"]],
    ).fetchall():
        new, status = figure(
            conn, product, lot["kind"], lot["stocked_on"], lot["thawed"]
        )
        facts = _facts(
            "recategorise",
            lot,
            product,
            now,
            perishable=either,
            new_must_confirm=product["food_category"] in MUST_CONFIRM,
            figure=status,
        )
        old = {key: lot[key] for key in DATE_KEYS}
        dated, removed = keep_within(
            apply(rules.decide(facts).result, old, new),
            old,
            lot["removed_date"],
            now,
            freezing=False,
        )
        if dated != old:
            _set_date(conn, lot, dated, removed)


def confirm(conn, product: dict, lot: dict) -> bool:
    """A person has checked the lot. False if the table refuses."""
    facts = _facts("confirm", lot, product, today(conn))
    if rules.decide(facts).result == rules.REFUSE:
        return False
    conn.execute(
        "UPDATE pantry.stock_lot SET confirmed_at = now() WHERE stock_lot_id = %s",
        [lot["stock_lot_id"]],
    )
    return True


def correct(conn, lot: dict, entered: date) -> None:
    """A person gives the date. It is learned for next time, but not from a thawed
    lot (its date says nothing about that), a backfilled one (arrival day unknown)
    or a bought frozen one (a pack date must not lengthen home freezing).
    `lot` carries the kind of its place."""
    printed = NO_DATE | {"best_before": entered, "date_provenance": "printed"}
    result = rules.decide(rules.Facts("correct")).result
    _set_date(conn, lot, apply(result, printed, NO_DATE))
    conn.execute(
        "UPDATE pantry.stock_lot SET confirmed_at = now() WHERE stock_lot_id = %s",
        [lot["stock_lot_id"]],
    )
    days = (entered - lot["stocked_on"]).days
    if days > 0 and not (lot["thawed"] or lot["backfilled"] or lot["bought_frozen"]):
        conn.execute(
            "INSERT INTO pantry.expiry_override VALUES (%s, %s, %s)"
            " ON CONFLICT (product_id, location_kind)"
            " DO UPDATE SET days = excluded.days",
            [lot["product_id"], lot["kind"], days],
        )


def review_queue(conn, within_days: int) -> list[dict]:
    """Lots a person should look at, with the reasons."""
    now = today(conn)
    lots = conn.execute(
        "SELECT s.*, p.name AS product, p.unit, p.food_category,"
        "       l.name AS location, l.kind, r.recommended"
        "  FROM pantry.lot_on_hand s"
        "  JOIN pantry.product p USING (product_id)"
        "  JOIN pantry.location l USING (location_id)"
        "  LEFT JOIN pantry.shelf_life r"
        "    ON (r.food_category, r.location_kind) = (s.shelf_category, s.shelf_kind)"
        " ORDER BY s.best_before NULLS FIRST, lower(p.name), s.stock_lot_id"
    ).fetchall()
    queue = []
    for lot in lots:
        reasons = []
        unchecked = lot["confirmed_at"] is None
        # perishable or uncategorised stock stays listed until it has a date
        undatable = lot["best_before"] is None and needs_date(lot["food_category"])
        if lot["best_before"] is None and (unchecked or undatable):
            reasons.append(
                "not recommended here" if lot["recommended"] is False else "no date"
            )
        elif (
            unchecked
            and lot["date_provenance"] != "printed"
            and lot["food_category"] in MUST_CONFIRM
            and lot["kind"] != "freezer"
            and not lot["thawed"]
        ):
            reasons.append("check the printed use-by date")
        confirmable = bool(reasons) and not undatable
        if lot["best_before"] and lot["best_before"] < now:
            reasons.append("past its date")
        elif lot["best_before"] and lot["best_before"] <= now + timedelta(within_days):
            reasons.append("use soon")
        if reasons:
            queue.append(lot | {"reasons": reasons, "confirmable": confirmable})
    return queue
