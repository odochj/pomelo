"""The pantry web app: server-rendered pages, boosted by HTMX."""

import logging
import secrets
import unicodedata
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated

import psycopg
from fastapi import FastAPI, Form, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

from pomelo import auth, headers, oidc
from pomelo import stock as lots
from pomelo.config import Settings
from pomelo.db import migrate

HERE = Path(__file__).parent


def _login_context(request: Request) -> dict:
    return {
        "csrf": getattr(request.state, "csrf", ""),
        "signed_in": getattr(request.state, "signed_in", False),
    }


templates = Jinja2Templates(
    directory=HERE / "templates", context_processors=[_login_context]
)

UNITS = ("g", "ml", "each")
NAME_MAX = 200  # also a check on pantry.product
LOCATION_MAX = 100  # also a check on pantry.location
LOCATION_KINDS = ("pantry", "fridge", "freezer")
# form value -> sign of the stored quantity
KINDS = ("in", "consume", "discard", "move")
PROVENANCE = {
    "printed": "entered",
    "default": "estimated",
    "learned": "learned",
    "none": "no date",
}
WARNINGS = {
    "not_recommended": "Saved, but storing that there is not recommended.",
    "thaw_pantry": "Saved, but frozen food should be thawed in the fridge.",
}
# redirects carry a code, never text, so a link cannot put words on the page
ERRORS = {
    "input": "Check the form: a value is missing or not valid.",
    "stock": "There is not that much in that location.",
    "duplicate": "That product already exists.",
    "gone": "That stock is no longer there.",
    "needs_date": "Give it a date, or give the product a category.",
    "long": f"Product names can be at most {NAME_MAX} characters.",
    "precision": "Quantities can have at most 3 decimal places.",
    "location_long": f"Location names can be at most {LOCATION_MAX} characters.",
    "location_taken": "There is already a location with that name.",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    app.state.url = settings.POSTGRES_URL
    app.state.expiry_days = settings.EXPIRY_DAYS
    app.state.settings = settings
    app.state.dev_csrf = secrets.token_urlsafe(32)
    if settings.auth_disabled:
        logging.getLogger("pomelo").warning(
            "POMELO_AUTH_DISABLED is set: there is NO LOGIN. Anyone who can reach"
            " this server can read and change everything. Local development only."
        )
        app.state.oidc = None
    else:
        if not any(settings.allowed):
            logging.getLogger("pomelo").warning(
                "No POMELO_OIDC_ALLOWED_* list is set: any account at the issuer can"
                " sign in."
            )
        app.state.oidc = oidc.Provider(
            settings.OIDC_ISSUER,
            settings.OIDC_CLIENT_ID,
            settings.OIDC_CLIENT_SECRET,
            settings.OIDC_REDIRECT_URL,
        )
    migrate(app.state.url)
    yield


# no slash redirects: behind the TLS proxy they would point at http://
app = FastAPI(
    title="Pomelo",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    redirect_slashes=False,
)
app.add_middleware(auth.Guard)
app.add_middleware(headers.SecurityHeaders)  # added last, so it wraps the guard
app.include_router(auth.router)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def _connect(request: Request, timeout: int = 5) -> psycopg.Connection:
    return psycopg.connect(
        request.app.state.url, row_factory=dict_row, connect_timeout=timeout
    )


def _back(
    path: str, error: str | None = None, warning: str | None = None
) -> RedirectResponse:
    # 303 even for errors: HTMX does not swap in a 4xx response
    if error:
        path = f"{path}?error={error}"
    elif warning:
        path = f"{path}?warning={warning}"
    return RedirectResponse(path, 303)


def _page(request: Request, name: str, error: str | None, **context):
    context["error"] = ERRORS.get(error)
    context["warning"] = WARNINGS.get(request.query_params.get("warning"))
    context["provenance"] = PROVENANCE
    return templates.TemplateResponse(request, name, context)


def _locations(conn) -> list[dict]:
    return conn.execute(
        "SELECT location_id, name, kind FROM pantry.location ORDER BY location_id"
    ).fetchall()


@app.exception_handler(Exception)
def failed(request: Request, exc: Exception):
    # answered outside the middleware, so it needs the headers itself
    return PlainTextResponse("Internal Server Error", 500, headers.SECURITY)


@app.exception_handler(RequestValidationError)
def invalid_form(request: Request, exc: RequestValidationError):
    """A missing or unreadable field gets the form's own error, not 422 JSON."""
    page = "/" + request.url.path.split("/")[1]
    return _back("/" if page == "/stock" else page, "input")


@app.get("/health")
def health(request: Request):
    try:
        # 2 seconds is the shortest connect timeout libpq allows
        with _connect(request, timeout=2) as conn:
            conn.execute("SET statement_timeout = '2s'")
            conn.execute("SELECT 1")
    except psycopg.Error:
        return JSONResponse({"status": "database unavailable"}, 503)
    return {"status": "ok"}


@app.get("/")
def stock(request: Request, error: str | None = None):
    with _connect(request) as conn:
        rows = conn.execute(
            "SELECT p.name AS product, p.unit, l.name AS location, s.quantity,"
            "       d.best_before, d.date_provenance,"
            "       EXISTS (SELECT 1 FROM pantry.lot_on_hand u"
            "                WHERE (u.product_id, u.location_id)"
            "                    = (s.product_id, s.location_id)"
            "                  AND u.best_before IS NULL) AS undated"
            "  FROM pantry.stock_on_hand s"
            "  JOIN pantry.product p USING (product_id)"
            "  JOIN pantry.location l USING (location_id)"
            "  LEFT JOIN LATERAL ("
            "       SELECT best_before, date_provenance FROM pantry.lot_on_hand h"
            "        WHERE (h.product_id, h.location_id)"
            "            = (s.product_id, s.location_id)"
            "        ORDER BY best_before NULLS LAST LIMIT 1) d ON true"
            " ORDER BY l.location_id, lower(p.name)"
        ).fetchall()
        products = conn.execute(
            "SELECT product_id, name, unit, sold_frozen FROM pantry.product"
            " ORDER BY lower(name)"
        ).fetchall()
        locations = _locations(conn)
    return _page(
        request,
        "stock.html",
        error,
        rows=rows,
        products=products,
        locations=locations,
    )


def _date(text: str) -> date:
    # bounded: a learned span of thousands of years would overflow date arithmetic
    value = date.fromisoformat(text)
    if not 2000 <= value.year <= 2100:
        raise ValueError("date out of range")
    return value


def _locked_product(conn, product_id: int) -> dict | None:
    # the lock stops two removals at once from both passing the stock check
    return conn.execute(
        "SELECT product_id, food_category, default_location_id, sold_frozen"
        "  FROM pantry.product WHERE product_id = %s FOR UPDATE",
        [product_id],
    ).fetchone()


@app.post("/stock")
def add_movement(
    request: Request,
    product_id: Annotated[int, Form()],
    kind: Annotated[str, Form()],
    quantity: Annotated[str, Form()],
    location_id: Annotated[str, Form()] = "",
    to_location_id: Annotated[str, Form()] = "",
    best_before: Annotated[str, Form()] = "",
    # the form pre-ticks this from the product; an unticked box sends nothing
    bought_frozen: Annotated[bool, Form()] = False,
    box_for: Annotated[str, Form()] = "",  # the product the box was drawn for
):
    try:
        amount = Decimal(quantity)
        location = int(location_id) if location_id else None
        target = int(to_location_id) if to_location_id else None
        entered = _date(best_before) if best_before else None
    except (InvalidOperation, ValueError):
        return _back("/", "input")
    # is_finite first: comparing NaN raises
    if kind not in KINDS or not amount.is_finite() or not 0 < amount < 10**6:
        return _back("/", "input")
    # refused, not rounded: the column holds 3 decimal places
    if amount != amount.quantize(Decimal("0.001")):
        return _back("/", "precision")

    warning = None
    with _connect(request) as conn:
        product = _locked_product(conn, product_id)
        if product is None:
            return _back("/", "input")
        if location is None:  # not "or": 0 is a bad id, not a blank
            location = product["default_location_id"]
        places = {row["location_id"]: row for row in _locations(conn)}
        if location not in places:
            return _back("/", "input")
        if kind == "in":
            # a box drawn for another product says nothing about this one
            ticked = bought_frozen if box_for == str(product_id) else None
            warning = lots.stock_in(
                conn, product, places[location], amount, entered, ticked
            )
        else:
            if kind == "move" and (target not in places or target == location):
                return _back("/", "input")
            taken = lots.take(conn, product_id, location, amount)
            if taken is None:
                return _back("/", "stock")
            if kind == "move":
                warning = lots.move(
                    conn, product, places[location], places[target], taken
                )
            else:
                for lot, part in taken:
                    lots.record(conn, lot, kind, -part)
    return _back("/", warning=warning)


@app.get("/products")
def products(request: Request, error: str | None = None):
    with _connect(request) as conn:
        rows = conn.execute(
            "SELECT p.product_id, p.name, p.unit, p.food_category, p.sold_frozen,"
            "       l.name AS location,"
            "       coalesce(sum(s.quantity), 0) AS quantity"
            "  FROM pantry.product p"
            "  JOIN pantry.location l ON l.location_id = p.default_location_id"
            "  LEFT JOIN pantry.stock_on_hand s USING (product_id)"
            " GROUP BY p.product_id, l.name ORDER BY lower(p.name)"
        ).fetchall()
        locations = _locations(conn)
        categories = _categories(conn)
    return _page(
        request,
        "products.html",
        error,
        rows=rows,
        locations=locations,
        units=UNITS,
        categories=categories,
        name_max=NAME_MAX,
    )


@app.post("/products")
def add_product(
    request: Request,
    name: Annotated[str, Form()],
    unit: Annotated[str, Form()],
    default_location_id: Annotated[int, Form()],
    food_category: Annotated[str, Form()] = "",
    sold_frozen: Annotated[bool, Form()] = False,
):
    name = _clean(name)
    if not name or "\x00" in name or unit not in UNITS:
        return _back("/products", "input")
    if len(name) > NAME_MAX:
        return _back("/products", "long")
    try:
        with _connect(request) as conn:
            if food_category and food_category not in _categories(conn):
                return _back("/products", "input")
            conn.execute(
                "INSERT INTO pantry.product"
                " (name, unit, default_location_id, food_category, sold_frozen)"
                " VALUES (%s, %s, %s, %s, %s)",
                [name, unit, default_location_id, food_category or None, sold_frozen],
            )
    except psycopg.errors.UniqueViolation:
        return _back("/products", "duplicate")
    except (psycopg.errors.ForeignKeyViolation, psycopg.DataError):
        return _back("/products", "input")
    return _back("/products")


@app.post("/products/{product_id}/category")
def set_category(
    request: Request,
    product_id: int,
    food_category: Annotated[str, Form()] = "",
    sold_frozen: Annotated[bool, Form()] = False,
):
    with _connect(request) as conn:
        product = _locked_product(conn, product_id)
        if product is None or (
            food_category and food_category not in _categories(conn)
        ):
            return _back("/products", "input")
        previous = product["food_category"]
        product["food_category"] = food_category or None
        conn.execute(
            "UPDATE pantry.product SET food_category = %s, sold_frozen = %s"
            " WHERE product_id = %s",
            [product["food_category"], sold_frozen, product_id],
        )
        lots.redate(conn, product, previous)
    return _back("/products")


def _locked_lot(conn, lot_id: int) -> tuple[dict, dict] | None:
    """A lot still in stock and its product, with the product row locked."""
    found = conn.execute(
        "SELECT product_id FROM pantry.stock_lot WHERE stock_lot_id = %s", [lot_id]
    ).fetchone()
    if found is None:
        return None
    product = _locked_product(conn, found["product_id"])
    lot = conn.execute(
        "SELECT s.*, l.kind FROM pantry.lot_on_hand s"
        "  JOIN pantry.location l USING (location_id) WHERE stock_lot_id = %s",
        [lot_id],
    ).fetchone()
    return (lot, product) if lot else None


@app.get("/review")
def review(request: Request, error: str | None = None):
    with _connect(request) as conn:
        rows = lots.review_queue(conn, request.app.state.expiry_days)
    return _page(request, "review.html", error, rows=rows)


@app.post("/review/{lot_id}/confirm")
def confirm_lot(request: Request, lot_id: int):
    with _connect(request) as conn:
        if (found := _locked_lot(conn, lot_id)) is None:
            return _back("/review", "gone")
        lot, product = found
        if not lots.confirm(conn, product, lot):
            return _back("/review", "needs_date")
    return _back("/review")


@app.post("/review/{lot_id}/date")
def correct_date(request: Request, lot_id: int, best_before: Annotated[str, Form()]):
    try:
        entered = _date(best_before)
    except ValueError:
        return _back("/review", "input")
    with _connect(request) as conn:
        if (found := _locked_lot(conn, lot_id)) is None:
            return _back("/review", "gone")
        lot, _ = found
        lots.correct(conn, lot, entered)
    return _back("/review")


@app.post("/review/{lot_id}/discard")
def discard_lot(request: Request, lot_id: int):
    with _connect(request) as conn:
        if (found := _locked_lot(conn, lot_id)) is None:
            return _back("/review", "gone")
        lot, _ = found
        lots.record(conn, lot, "discard", -lot["quantity"])
    return _back("/review")


def _categories(conn) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT food_category FROM pantry.shelf_life ORDER BY 1"
    ).fetchall()
    return [row["food_category"] for row in rows]


def _clean(name: str) -> str:
    # invisible format characters (zero-width space and the like) would let two
    # names that look the same both pass the unique index
    visible = "".join(c for c in name if unicodedata.category(c) != "Cf")
    return " ".join(visible.split())


def _location_name_error(name: str) -> str | None:
    if not name or "\x00" in name:
        return "input"
    return "location_long" if len(name) > LOCATION_MAX else None


@app.get("/locations")
def locations(request: Request, error: str | None = None):
    with _connect(request) as conn:
        rows = _locations(conn)
    return _page(
        request,
        "locations.html",
        error,
        rows=rows,
        kinds=LOCATION_KINDS,
        name_max=LOCATION_MAX,
    )


@app.post("/locations")
def add_location(
    request: Request,
    name: Annotated[str, Form()],
    kind: Annotated[str, Form()],
):
    name = _clean(name)
    error = _location_name_error(name)
    if error or kind not in LOCATION_KINDS:
        return _back("/locations", error or "input")
    try:
        with _connect(request) as conn:
            conn.execute(
                "INSERT INTO pantry.location (name, kind) VALUES (%s, %s)",
                [name, kind],
            )
    except psycopg.errors.UniqueViolation:
        return _back("/locations", "location_taken")
    return _back("/locations")


# only the name changes: a different kind would change shelf lives under the stock
@app.post("/locations/{location_id}")
def rename_location(request: Request, location_id: int, name: Annotated[str, Form()]):
    name = _clean(name)
    if error := _location_name_error(name):
        return _back("/locations", error)
    try:
        with _connect(request) as conn:
            updated = conn.execute(
                "UPDATE pantry.location SET name = %s WHERE location_id = %s",
                [name, location_id],
            ).rowcount
    except psycopg.errors.UniqueViolation:
        return _back("/locations", "location_taken")
    return _back("/locations", None if updated else "input")
