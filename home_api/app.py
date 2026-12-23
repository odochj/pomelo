"""The pantry web app: server-rendered pages, boosted by HTMX."""

import unicodedata
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated

import psycopg
from fastapi import FastAPI, Form, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

from home_api.config import Settings
from home_api.db import migrate

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")

UNITS = ("g", "ml", "each")
NAME_MAX = 200  # also a check on pantry.product
LOCATION_MAX = 100  # also a check on pantry.location
LOCATION_KINDS = ("pantry", "fridge", "freezer")
# form value -> sign of the stored quantity
KINDS = {"in": 1, "consume": -1, "discard": -1}
# redirects carry a code, never text, so a link cannot put words on the page
ERRORS = {
    "input": "Check the form: a value is missing or not valid.",
    "stock": "There is not that much in that location.",
    "duplicate": "That product already exists.",
    "long": f"Product names can be at most {NAME_MAX} characters.",
    "precision": "Quantities can have at most 3 decimal places.",
    "location_long": f"Location names can be at most {LOCATION_MAX} characters.",
    "location_taken": "There is already a location with that name.",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.url = Settings().POSTGRES_URL
    migrate(app.state.url)
    yield


app = FastAPI(title="Home API", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def _connect(request: Request, timeout: int = 5) -> psycopg.Connection:
    return psycopg.connect(
        request.app.state.url, row_factory=dict_row, connect_timeout=timeout
    )


def _back(path: str, error: str | None = None) -> RedirectResponse:
    # 303 even for errors: HTMX does not swap in a 4xx response
    return RedirectResponse(f"{path}?error={error}" if error else path, 303)


def _page(request: Request, name: str, error: str | None, **context):
    context["error"] = ERRORS.get(error)
    return templates.TemplateResponse(request, name, context)


def _locations(conn) -> list[dict]:
    return conn.execute(
        "SELECT location_id, name, kind FROM pantry.location ORDER BY location_id"
    ).fetchall()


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
            "SELECT p.name AS product, p.unit, l.name AS location, s.quantity"
            "  FROM pantry.stock_on_hand s"
            "  JOIN pantry.product p USING (product_id)"
            "  JOIN pantry.location l USING (location_id)"
            " ORDER BY l.location_id, lower(p.name)"
        ).fetchall()
        products = conn.execute(
            "SELECT product_id, name, unit FROM pantry.product ORDER BY lower(name)"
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


@app.post("/stock")
def add_movement(
    request: Request,
    product_id: Annotated[int, Form()],
    kind: Annotated[str, Form()],
    quantity: Annotated[str, Form()],
    location_id: Annotated[str, Form()] = "",
):
    try:
        amount = Decimal(quantity)
        location = int(location_id) if location_id else None
    except (InvalidOperation, ValueError):
        return _back("/", "input")
    # is_finite first: comparing NaN raises
    if kind not in KINDS or not amount.is_finite() or not 0 < amount < 10**6:
        return _back("/", "input")
    # refused, not rounded: the column holds 3 decimal places
    if amount != amount.quantize(Decimal("0.001")):
        return _back("/", "precision")

    with _connect(request) as conn:
        # the lock stops two removals at once from both passing the stock check
        product = conn.execute(
            "SELECT default_location_id FROM pantry.product"
            " WHERE product_id = %s FOR UPDATE",
            [product_id],
        ).fetchone()
        if product is None:
            return _back("/", "input")
        if location is None:  # not "or": 0 is a bad id, not a blank
            location = product["default_location_id"]
        if location not in {row["location_id"] for row in _locations(conn)}:
            return _back("/", "input")
        if KINDS[kind] < 0:
            held = conn.execute(
                "SELECT quantity FROM pantry.stock_on_hand"
                " WHERE product_id = %s AND location_id = %s",
                [product_id, location],
            ).fetchone()
            if held is None or held["quantity"] < amount:
                return _back("/", "stock")
        conn.execute(
            "INSERT INTO pantry.stock_movement"
            " (product_id, location_id, kind, quantity) VALUES (%s, %s, %s, %s)",
            [product_id, location, kind, amount * KINDS[kind]],
        )
    return _back("/")


@app.get("/products")
def products(request: Request, error: str | None = None):
    with _connect(request) as conn:
        rows = conn.execute(
            "SELECT p.name, p.unit, l.name AS location,"
            "       coalesce(sum(s.quantity), 0) AS quantity"
            "  FROM pantry.product p"
            "  JOIN pantry.location l ON l.location_id = p.default_location_id"
            "  LEFT JOIN pantry.stock_on_hand s USING (product_id)"
            " GROUP BY p.product_id, l.name ORDER BY lower(p.name)"
        ).fetchall()
        locations = _locations(conn)
    return _page(
        request,
        "products.html",
        error,
        rows=rows,
        locations=locations,
        units=UNITS,
        name_max=NAME_MAX,
    )


@app.post("/products")
def add_product(
    request: Request,
    name: Annotated[str, Form()],
    unit: Annotated[str, Form()],
    default_location_id: Annotated[int, Form()],
):
    name = " ".join(name.split())
    if not name or "\x00" in name or unit not in UNITS:
        return _back("/products", "input")
    if len(name) > NAME_MAX:
        return _back("/products", "long")
    try:
        with _connect(request) as conn:
            conn.execute(
                "INSERT INTO pantry.product (name, unit, default_location_id)"
                " VALUES (%s, %s, %s)",
                [name, unit, default_location_id],
            )
    except psycopg.errors.UniqueViolation:
        return _back("/products", "duplicate")
    except (psycopg.errors.ForeignKeyViolation, psycopg.DataError):
        return _back("/products", "input")
    return _back("/products")


def _location_name(name: str) -> str:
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
    name = _location_name(name)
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
    name = _location_name(name)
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
