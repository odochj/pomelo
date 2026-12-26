"""Recipes, what can be cooked now, cooking, and the shopping list.

Recipes are written by people. The only writes to pantry.recipe and
pantry.recipe_ingredient are made here, on a connection as pantry_recipe_writer.
"""

import logging
import secrets
from decimal import Decimal, InvalidOperation
from typing import Annotated
from urllib.parse import urlsplit

import psycopg
from fastapi import APIRouter, Depends, Form, Request
from psycopg.rows import dict_row

from pomelo import recipe_importer, stock
from pomelo.db import migrate
from pomelo.units import FRACTIONS, UNITS, normalise, parse_line
from pomelo.web import back, connect, page, quantity

router = APIRouter()
SELLER = "recipe"  # the aliases that belong to recipe ingredients
TITLE_MAX, LINE_MAX, METHOD_MAX, NOTES_MAX = 200, 300, 20_000, 2_000
MAX_LINES = 100
BLANK_ROWS = 6
STORED_UNITS = tuple(dict.fromkeys(UNITS.values()))
THREE = Decimal("0.001")
HUNDREDTH = Decimal("0.01")
QUANTITY_MAX = Decimal("9999999.999")  # what numeric(10,3) holds


FOUND = (
    "SELECT to_regclass('pantry.recipe') IS NOT NULL AS tables,"
    "       to_regclass('pantry.cookable') IS NOT NULL AS views"
)
NOT_THERE = "The recipe tables are not there yet: see the README."
BROKEN = "The recipe pages could not be set up: see the app's log."


def _ready(request: Request, conn) -> bool:
    """Whether recipes can be used, building on the tables if they have just
    been made."""
    found = conn.execute(FOUND).fetchone()
    if found["tables"] and not found["views"]:
        migrate(request.app.state.url)
        found = conn.execute(FOUND).fetchone()
    return found["tables"] and found["views"]


def _writer(request: Request) -> psycopg.Connection:
    return psycopg.connect(
        request.app.state.recipe_url, row_factory=dict_row, connect_timeout=5
    )


def _product_for(conn, name: str) -> int | None:
    """A remembered alias, or else a product of exactly that name."""
    key = normalise(name)
    row = conn.execute(
        "SELECT product_id FROM pantry.product_alias"
        " WHERE seller = %s AND raw_text_norm = %s",
        [SELLER, key],
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT product_id FROM pantry.product WHERE lower(name) = %s", [key]
        ).fetchone()
    return row["product_id"] if row else None


def _number(text: str) -> Decimal | None:
    """A quantity as typed; None if blank. ValueError if it cannot be stored."""
    if not text.strip():
        return None
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        raise ValueError("not a number") from None
    if not value.is_finite() or not 0 <= value < 10**6:
        raise ValueError("out of range")
    return value.quantize(THREE)


def _web_address(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:  # "http://[" and the like
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


@router.get("/recipes")
def recipes(request: Request, error: str | None = None):
    return _list_page(request, error)


def _list_page(request: Request, error: str | None, message: str | None = None):
    with connect(request) as conn:
        ready = _ready(request, conn)
        off = None
        if not ready:
            off = BROKEN if conn.execute(FOUND).fetchone()["tables"] else NOT_THERE
        rows = []
        if ready:
            today = stock.today(conn)
            rows = conn.execute(
                "SELECT c.*,"
                "  (SELECT count(*) FROM pantry.cookable_ingredient i"
                "    WHERE i.recipe_id = c.recipe_id AND i.have > 0"
                "      AND i.soonest <= %s::date + %s) AS soon,"
                "  EXISTS (SELECT 1 FROM pantry.cookable_ingredient i"
                "    WHERE i.recipe_id = c.recipe_id AND i.past) AS past,"
                "  EXISTS (SELECT 1 FROM pantry.cookable_ingredient i"
                "    WHERE i.recipe_id = c.recipe_id AND i.unchecked"
                "      AND NOT i.missing) AS unchecked,"
                "  m.product_id, m.product"
                "  FROM pantry.cookable c"
                "  LEFT JOIN LATERAL (SELECT product_id, product"
                "       FROM pantry.cookable_ingredient i"
                "      WHERE i.recipe_id = c.recipe_id AND i.missing"
                "      ORDER BY product_id LIMIT 1) m ON true"
                " ORDER BY soon DESC, lower(c.title), c.recipe_id",
                [today, request.app.state.expiry_days],
            ).fetchall()
    return page(
        request,
        "recipes.html",
        error,
        ready=ready,
        off=off,
        writable=ready and bool(request.app.state.recipe_url),
        full=[r for r in rows if not r["missing"] and not r["unmapped"]],
        almost=[r for r in rows if r["missing"] == 1 and not r["unmapped"]],
        others=[r for r in rows if r["missing"] > 1 or r["unmapped"]],
        message=message,
    )


def _form_page(request: Request, recipe: dict, message: str | None = None):
    return page(
        request,
        "recipe_form.html",
        None,
        recipe=recipe,
        units=STORED_UNITS,
        message=message,
    )


def _blank_row() -> dict:
    return dict.fromkeys(("raw", "quantity", "unit", "name", "line_id"), "") | {
        "optional": False
    }


def _writable(request: Request) -> bool:
    with connect(request) as conn:
        return _ready(request, conn) and bool(request.app.state.recipe_url)


@router.get("/recipes/new")
def new_recipe(request: Request):
    if not _writable(request):
        return back("/recipes", "recipes_off")
    recipe = {
        key: ""
        for key in ("title", "servings", "method", "source_url", "author", "notes")
    }
    recipe |= {"prep_minutes": "", "cook_minutes": ""}
    recipe["lines"] = [_blank_row() for _ in range(BLANK_ROWS)]
    return _form_page(request, recipe)


@router.get("/recipes/new/row")
def new_row(request: Request):
    return page(request, "recipe_row.html", None, line=_blank_row(), units=STORED_UNITS)


@router.post("/recipes/import")
def preview_import(request: Request, url: Annotated[str, Form()]):
    """Fetch and show. Nothing is saved until the person saves the form."""
    if not _writable(request):
        return back("/recipes", "recipes_off")
    try:
        found = recipe_importer.import_recipe(url)
    except recipe_importer.ImportFailed as error:
        return _list_page(request, None, str(error))
    lines = []
    for raw in found.pop("ingredients")[:MAX_LINES]:
        quantity, unit, name = parse_line(raw)
        lines.append(
            {
                "raw": raw[:LINE_MAX],
                "quantity": "" if quantity is None else f"{round(quantity, 3):g}",
                "unit": unit or "",
                "name": name[:LINE_MAX],
                "optional": False,
            }
        )
    recipe = {k: "" if v is None else v for k, v in found.items()}
    recipe |= {"notes": "", "lines": lines or [_blank_row()]}
    return _form_page(request, recipe)


def recipe_fields(
    title: Annotated[str, Form()] = "",
    servings: Annotated[str, Form()] = "",
    method: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
    author: Annotated[str, Form()] = "",
    prep_minutes: Annotated[str, Form()] = "",
    cook_minutes: Annotated[str, Form()] = "",
    source_url: Annotated[str, Form()] = "",
    # one of each per ingredient row, in order
    raw: Annotated[list[str], Form()] = [],
    quantity: Annotated[list[str], Form()] = [],
    unit: Annotated[list[str], Form()] = [],
    name: Annotated[list[str], Form()] = [],
    need: Annotated[list[str], Form()] = [],
    line_id: Annotated[list[str], Form()] = [],  # of a stored line being edited
) -> dict:
    """The recipe form as typed."""
    # an empty field is not sent as a list item by every client: pad
    columns = (raw, quantity, unit, name, need, line_id)
    count = max(map(len, columns), default=0)
    rows = [
        {
            "raw": " ".join(r.split()),
            "quantity": q.strip(),
            "unit": u,
            "name": " ".join(n.split()),
            "optional": o == "optional",
            "line_id": line,
        }
        for r, q, u, n, o, line in zip(*(x + [""] * (count - len(x)) for x in columns))
    ]
    return {
        "title": " ".join(title.split()),
        "servings": servings.strip(),
        "method": method.replace("\r\n", "\n").strip(),
        "notes": notes.strip(),
        "author": " ".join(author.split()),
        "prep_minutes": prep_minutes.strip(),
        "cook_minutes": cook_minutes.strip(),
        "source_url": source_url.strip(),
        "lines": rows or [_blank_row()],
    }


Fields = Annotated[dict, Depends(recipe_fields)]


def _servings(text: str) -> Decimal | None:
    value = _number(text)  # also refuses what is not a number
    if value is None:
        return None
    exact = Decimal(text.strip())
    # before rounding: 9999.999 would round up to more than the column holds
    if not HUNDREDTH <= exact <= Decimal("9999.99"):
        raise ValueError("servings out of range")
    return exact.quantize(HUNDREDTH)


def _checked(recipe: dict) -> tuple[list, list]:
    """(column values, ingredient lines), or ValueError with what to tell."""
    # "written" is set when editing: the text to store, "" for a line cleared away
    used = [
        r
        for r in recipe["lines"]
        if r["name"] or r["quantity"] or r.get("written", r["raw"])
    ]
    if not recipe["title"] or len(recipe["title"]) > TITLE_MAX:
        raise ValueError(f"Give it a title of at most {TITLE_MAX} characters.")
    if not used or len(used) > MAX_LINES:
        raise ValueError(f"Give it between 1 and {MAX_LINES} ingredients.")
    if (
        len(recipe["method"]) > METHOD_MAX
        or len(recipe["notes"]) > NOTES_MAX
        or len(recipe["author"]) > TITLE_MAX
        or len(recipe["source_url"]) > 2000
    ):
        raise ValueError("One of the texts is too long.")
    if recipe["source_url"] and not _web_address(recipe["source_url"]):
        raise ValueError("The source address must be http or https.")
    if "\x00" in "".join(str(v) for v in recipe.values()):
        raise ValueError("The text holds a character that cannot be saved.")
    wrong = ValueError(
        "Each ingredient needs a name; quantities, servings and minutes must be"
        " numbers above zero."
    )
    try:
        serves = _servings(recipe["servings"])
        minutes = [_number(recipe[k]) for k in ("prep_minutes", "cook_minutes")]
        if any(m is not None and m != int(m) for m in minutes):
            raise wrong
        lines = []
        for row in used:
            amount = _number(row["quantity"])
            if amount == 0 or not row["name"] or row["unit"] not in ("", *STORED_UNITS):
                raise wrong
            written = row.get("written") or row["raw"] or _written(row)
            if len(written) > LINE_MAX or "\x00" in written + row["name"]:
                raise wrong
            lines.append((written, row, amount))
    except ValueError:
        raise wrong from None
    values = [
        recipe["title"],
        recipe["author"] or None,
        serves,
        *minutes,
        recipe["method"],
        recipe["notes"] or None,
    ]
    return values, lines


def _written(row: dict) -> str:
    """A line made from the fields. A name that starts with a number is already a
    whole written line, so nothing is put in front of it."""
    if row["name"] and (row["name"][0].isdigit() or row["name"][0] in FRACTIONS):
        return row["name"]
    return " ".join(p for p in (row["quantity"], row["unit"], row["name"]) if p)


def _edited(row: dict, stored: dict | None) -> tuple[str, int | None]:
    """(written text, product to keep) for a submitted row, against the stored
    line it came from."""
    if not row["name"] and not row["quantity"]:
        return "", None
    if stored is None:
        return _written(row), None
    was = _as_row(stored)
    # the parser could not split it: the name box holds the whole line
    whole = was["name"] == " ".join(stored["raw_text"].split())
    if row["name"] != was["name"]:
        return (row["name"] if whole else _written(row)), None
    same_amount = (row["quantity"], row["unit"]) == (was["quantity"], was["unit"])
    text = stored["raw_text"] if whole or same_amount else _written(row)
    return text, stored["product_id"]


def _store_lines(writer, conn, recipe_id: int, lines: list):
    """Insert the new lines, change the kept ones in place and drop the rest."""
    kept = [row["id"] for _, row, _ in lines if row.get("id")]
    writer.execute(
        "DELETE FROM pantry.recipe_ingredient"
        " WHERE recipe_id = %s AND NOT recipe_ingredient_id = ANY(%s)",
        [recipe_id, kept],
    )
    # out of the way first: (recipe_id, position) is unique at every step
    writer.execute(
        "UPDATE pantry.recipe_ingredient SET position = position + %s"
        " WHERE recipe_id = %s",
        [MAX_LINES * 10, recipe_id],
    )
    for position, (written, row, amount) in enumerate(lines, 1):
        product = row.get("product") or _product_for(conn, row["name"])
        values = [
            position,
            written,
            product,
            amount,
            row["unit"] or None,
            row["optional"],
        ]
        if row.get("id"):
            writer.execute(
                "UPDATE pantry.recipe_ingredient SET position = %s, raw_text = %s,"
                "  product_id = %s, quantity = %s, unit = %s, optional = %s"
                " WHERE recipe_ingredient_id = %s AND recipe_id = %s",
                [*values, row["id"], recipe_id],
            )
        else:
            writer.execute(
                "INSERT INTO pantry.recipe_ingredient (position, raw_text,"
                "  product_id, quantity, unit, optional, recipe_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [*values, recipe_id],
            )


@router.post("/recipes")
def save_recipe(request: Request, recipe: Fields):
    if not _writable(request):
        return back("/recipes", "recipes_off")
    try:
        values, lines = _checked(recipe)
    except ValueError as error:
        return _form_page(request, recipe, str(error))
    origin = "imported_url" if recipe["source_url"] else "manual"
    try:
        with _writer(request) as writer, connect(request) as conn:
            recipe_id = writer.execute(
                "INSERT INTO pantry.recipe (title, author, servings, prep_minutes,"
                "  cook_minutes, method, notes, origin, source_url)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING recipe_id",
                [*values, origin, recipe["source_url"] or None],
            ).fetchone()["recipe_id"]
            _store_lines(writer, conn, recipe_id, lines)
    except psycopg.errors.UniqueViolation:
        return _form_page(
            request, recipe, "A recipe from that address is already saved."
        )
    return back(f"/recipes/{recipe_id}")


def _as_row(line: dict) -> dict:
    """A stored ingredient as the form shows it."""
    amount = line["quantity"]
    return {
        "raw": line["raw_text"],
        "quantity": "" if amount is None else f"{amount.normalize():f}",
        "unit": line["unit"] or "",
        "name": parse_line(line["raw_text"])[2],
        "optional": line["optional"],
        "line_id": line["recipe_ingredient_id"],
    }


@router.get("/recipes/{recipe_id}/edit")
def edit_form(request: Request, recipe_id: int):
    if not _writable(request):
        return back("/recipes", "recipes_off")
    with connect(request) as conn:
        found = _recipe(conn, recipe_id)
    if found is None:
        return back("/recipes", "input")
    recipe = {k: "" if v is None else v for k, v in found.items()}
    recipe["servings"] = (
        "" if found["servings"] is None else quantity(found["servings"])
    )
    recipe["lines"] = [_as_row(line) for line in found["lines"]]
    return _form_page(request, recipe)


@router.post("/recipes/{recipe_id}")
def update_recipe(request: Request, recipe_id: int, recipe: Fields):
    """Origin and source address stay as they were, whatever the form sends."""
    if not _writable(request):
        return back("/recipes", "recipes_off")
    with connect(request) as conn, _writer(request) as writer:
        stored = writer.execute(
            "SELECT source_url FROM pantry.recipe WHERE recipe_id = %s FOR UPDATE",
            [recipe_id],
        ).fetchone()
        if stored is None:
            return back("/recipes", "input")
        recipe |= {"recipe_id": recipe_id, "source_url": stored["source_url"] or ""}
        # by row id: two lines may be written alike
        old = {
            str(line["recipe_ingredient_id"]): line
            for line in _recipe(conn, recipe_id)["lines"]
        }
        for row in recipe["lines"]:
            line = old.pop(row["line_id"], None)
            row["id"] = line["recipe_ingredient_id"] if line else None
            row["written"], row["product"] = _edited(row, line)
        try:
            values, lines = _checked(recipe)
        except ValueError as error:
            return _form_page(request, recipe, str(error))
        writer.execute(
            "UPDATE pantry.recipe SET title = %s, author = %s, servings = %s,"
            "  prep_minutes = %s, cook_minutes = %s, method = %s, notes = %s,"
            "  updated_at = now() WHERE recipe_id = %s",
            [*values, recipe_id],
        )
        _store_lines(writer, conn, recipe_id, lines)
    return back(f"/recipes/{recipe_id}")


@router.get("/recipes/{recipe_id}/delete")
def confirm_delete(request: Request, recipe_id: int):
    if not _writable(request):
        return back("/recipes", "recipes_off")
    with connect(request) as conn:
        recipe = _recipe(conn, recipe_id)
    if recipe is None:
        return back("/recipes", "input")
    return page(request, "recipe_delete.html", None, recipe=recipe)


@router.post("/recipes/{recipe_id}/delete")
def delete_recipe(
    request: Request, recipe_id: int, confirm: Annotated[str, Form()] = ""
):
    if not _writable(request):
        return back("/recipes", "recipes_off")
    if confirm != "yes":
        return back(f"/recipes/{recipe_id}/delete")
    with _writer(request) as writer:
        # its ingredients go with it; its meals stay, without the link
        writer.execute("DELETE FROM pantry.recipe WHERE recipe_id = %s", [recipe_id])
    return back("/recipes")


def unmapped(request: Request, conn) -> tuple[list, list]:
    """For the review screen: ingredient lines with no product, and the products."""
    if not request.app.state.recipe_url:
        return [], []
    try:
        with conn.transaction():  # so a failure here leaves the rest of the page
            if not _ready(request, conn):
                return [], []
            return _unmapped(conn)
    except psycopg.Error:
        logging.getLogger("pomelo").exception("Could not list unmatched ingredients")
        return [], []


def _unmapped(conn) -> tuple[list, list]:
    lines = conn.execute(
        "SELECT i.recipe_ingredient_id, i.raw_text, r.title"
        "  FROM pantry.recipe_ingredient i JOIN pantry.recipe r USING (recipe_id)"
        " WHERE i.product_id IS NULL ORDER BY lower(r.title), i.recipe_id, i.position"
    ).fetchall()
    products = conn.execute(
        "SELECT product_id, name, unit FROM pantry.product ORDER BY lower(name)"
    ).fetchall()
    return lines, products


@router.post("/recipes/ingredients/{ingredient_id}/product")
def map_ingredient(
    request: Request, ingredient_id: int, product_id: Annotated[int, Form()]
):
    """A person says which product a line means; remembered for next time."""
    if not _writable(request):
        return back("/review", "recipes_off")
    with connect(request) as conn, _writer(request) as writer:
        line = conn.execute(
            "SELECT raw_text FROM pantry.recipe_ingredient"
            " WHERE recipe_ingredient_id = %s",
            [ingredient_id],
        ).fetchone()
        known = conn.execute(
            "SELECT 1 FROM pantry.product WHERE product_id = %s", [product_id]
        ).fetchone()
        if not line or not known:
            return back("/review", "input")
        key = normalise(parse_line(line["raw_text"])[2])
        same = [ingredient_id]
        if key:
            conn.execute(
                "INSERT INTO pantry.product_alias VALUES (%s, %s, %s)"
                " ON CONFLICT (seller, raw_text_norm)"
                " DO UPDATE SET product_id = excluded.product_id",
                [SELLER, key, product_id],
            )
            same += [
                row["recipe_ingredient_id"]
                for row in conn.execute(
                    "SELECT recipe_ingredient_id, raw_text"
                    "  FROM pantry.recipe_ingredient WHERE product_id IS NULL"
                )
                if normalise(parse_line(row["raw_text"])[2]) == key
            ]
        writer.execute(
            "UPDATE pantry.recipe_ingredient SET product_id = %s"
            " WHERE recipe_ingredient_id = ANY(%s)",
            [product_id, same],
        )
    return back("/review")


def _recipe(conn, recipe_id: int) -> dict | None:
    recipe = conn.execute(
        "SELECT * FROM pantry.recipe WHERE recipe_id = %s", [recipe_id]
    ).fetchone()
    if recipe:
        recipe["lines"] = conn.execute(
            "SELECT recipe_ingredient_id, raw_text, quantity, unit, optional,"
            "       product_id"
            "  FROM pantry.recipe_ingredient"
            " WHERE recipe_id = %s ORDER BY position",
            [recipe_id],
        ).fetchall()
    return recipe


@router.get("/recipes/{recipe_id}")
def show_recipe(request: Request, recipe_id: int, error: str | None = None):
    with connect(request) as conn:
        recipe = _recipe(conn, recipe_id) if _ready(request, conn) else None
    if recipe is None:
        return back("/recipes", "input")
    link = recipe["source_url"]
    return page(
        request,
        "recipe.html",
        error,
        recipe=recipe,
        writable=bool(request.app.state.recipe_url),
        link=link if link and _web_address(link) else None,
    )


@router.post("/recipes/{recipe_id}/shop")
def add_to_shopping(
    request: Request, recipe_id: int, product_id: Annotated[int, Form()]
):
    with connect(request) as conn:
        if not _ready(request, conn):
            return back("/recipes", "recipes_off")
        row = conn.execute(
            "SELECT needed, have FROM pantry.cookable_ingredient"
            " WHERE recipe_id = %s AND product_id = %s AND missing",
            [recipe_id, product_id],
        ).fetchone()
        if row is None:
            return back("/recipes", "input")
        short = None
        if row["needed"] is not None:
            short = row["needed"] - max(row["have"], 0)
        if short is not None and short > QUANTITY_MAX:
            return back("/recipes", "too_much")
        conn.execute(
            "INSERT INTO pantry.shopping_list_item (product_id, quantity)"
            " VALUES (%s, %s) ON CONFLICT (product_id) WHERE done_at IS NULL"
            " DO UPDATE SET quantity ="
            "  greatest(shopping_list_item.quantity, excluded.quantity)",
            [product_id, short if short and short > 0 else None],
        )
    return back("/shopping")


@router.get("/shopping")
def shopping(request: Request, error: str | None = None):
    with connect(request) as conn:
        rows = conn.execute(
            "SELECT s.shopping_list_item_id, s.quantity, p.name, p.unit"
            "  FROM pantry.shopping_list_item s JOIN pantry.product p USING (product_id)"
            " WHERE s.done_at IS NULL ORDER BY lower(p.name)"
        ).fetchall()
    return page(request, "shopping.html", error, rows=rows)


@router.post("/shopping/{item_id}/done")
def shopping_done(request: Request, item_id: int):
    with connect(request) as conn:
        conn.execute(
            "UPDATE pantry.shopping_list_item SET done_at = now()"
            " WHERE shopping_list_item_id = %s AND done_at IS NULL",
            [item_id],
        )
    return back("/shopping")


def _cook_rows(conn, recipe_id: int) -> list[dict]:
    return conn.execute(
        "SELECT product_id, product, unit, needed, have, optional, unchecked, past"
        "  FROM pantry.cookable_ingredient WHERE recipe_id = %s"
        " ORDER BY optional, lower(product), product_id",
        [recipe_id],
    ).fetchall()


def _cook_page(request, recipe, rows, amounts, key, short=(), message=None):
    return page(
        request,
        "cook.html",
        None,
        recipe=recipe,
        rows=rows,
        amounts=amounts,
        key=key,
        short=short,
        message=message,
    )


@router.get("/recipes/{recipe_id}/cook")
def cook_form(request: Request, recipe_id: int):
    with connect(request) as conn:
        recipe = _recipe(conn, recipe_id) if _ready(request, conn) else None
        if recipe is None:
            return back("/recipes", "input")
        rows = _cook_rows(conn, recipe_id)
    # suggested: what the recipe asks for; blank where that cannot be told
    amounts = {
        r["product_id"]: "" if r["needed"] is None else f"{r['needed'].normalize():f}"
        for r in rows
    }
    return _cook_page(request, recipe, rows, amounts, secrets.token_urlsafe(16))


def _take(conn, product_id: int, amount: Decimal) -> tuple[list, Decimal]:
    """Lots to use, wherever they are (the freezer last, then as take() orders
    them), and how much of the amount no lot covers."""
    lots = conn.execute(
        "SELECT s.* FROM pantry.lot_on_hand s"
        "  JOIN pantry.location l USING (location_id) WHERE s.product_id = %s"
        " ORDER BY l.kind = 'freezer', s.best_before NULLS FIRST, s.stocked_on,"
        "          s.stock_lot_id",
        [product_id],
    ).fetchall()
    taken = []
    for lot in lots:
        part = min(lot["quantity"], amount)
        if part > 0:
            taken.append((lot, part))
            amount -= part
    return taken, amount


@router.post("/recipes/{recipe_id}/cook")
def cook(
    request: Request,
    recipe_id: int,
    key: Annotated[str, Form()],
    product_id: Annotated[list[int], Form()] = [],
    amount: Annotated[list[str], Form()] = [],
    use_up: Annotated[bool, Form()] = False,
):
    with connect(request) as conn:
        recipe = _recipe(conn, recipe_id) if _ready(request, conn) else None
        if recipe is None or not 8 <= len(key) <= 64 or "\x00" in key:
            return back("/recipes", "input")
        rows = _cook_rows(conn, recipe_id)
        typed = dict(zip(product_id, amount + [""] * len(product_id)))
        try:
            if not set(typed) <= {r["product_id"] for r in rows}:
                raise ValueError
            used = {p: _number(a) for p, a in typed.items()}
        except ValueError:
            return _cook_page(
                request, recipe, rows, typed, key, message="Check the amounts."
            )
        # in id order, so two cooks cannot deadlock
        for product in sorted(used):
            conn.execute(
                "SELECT 1 FROM pantry.product WHERE product_id = %s FOR UPDATE",
                [product],
            )
        if conn.execute(
            "SELECT 1 FROM pantry.meal WHERE request_key = %s", [key]
        ).fetchone():
            return back("/recipes")  # already saved
        plan, short = [], []
        for product, wanted in sorted(used.items()):
            if wanted:
                taken, uncovered = _take(conn, product, wanted)
                plan += taken
                if uncovered:
                    short.append(product)
        if short and not use_up:
            return _cook_page(request, recipe, rows, typed, key, short=short)
        # the key decides: of two Saves at once, one inserts and the other does not
        meal = conn.execute(
            "INSERT INTO pantry.meal (recipe_id, title, request_key)"
            " VALUES (%s, %s, %s) ON CONFLICT (request_key) DO NOTHING"
            " RETURNING meal_id",
            [recipe_id, recipe["title"], key],
        ).fetchone()
        if meal is None:
            return back("/recipes")  # already saved
        meal = meal["meal_id"]
        for lot, part in plan:
            stock.record(conn, lot, "consume", -part, meal)
    return back("/recipes")
