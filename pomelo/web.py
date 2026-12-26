"""What every page shares: templates, the database connection and the messages."""

from pathlib import Path

import psycopg
from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

HERE = Path(__file__).parent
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
NAME_MAX = 200  # also a check on pantry.product
LOCATION_MAX = 100  # also a check on pantry.location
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
    "recipes_off": "Recipes are not set up: see the README.",
    "too_much": "That is more than the shopping list can hold.",
}


def _login_context(request: Request) -> dict:
    return {
        "csrf": getattr(request.state, "csrf", ""),
        "signed_in": getattr(request.state, "signed_in", False),
    }


templates = Jinja2Templates(
    directory=HERE / "templates", context_processors=[_login_context]
)


def quantity(value) -> str:
    """1.500 as "1.5", 400.000 as "400", nothing as ""."""
    return "" if value is None else f"{value.normalize():f}"


templates.env.filters["qty"] = quantity


def connect(request: Request, timeout: int = 5) -> psycopg.Connection:
    return psycopg.connect(
        request.app.state.url, row_factory=dict_row, connect_timeout=timeout
    )


def back(
    path: str, error: str | None = None, warning: str | None = None
) -> RedirectResponse:
    # 303 even for errors: HTMX does not swap in a 4xx response
    if error:
        path = f"{path}?error={error}"
    elif warning:
        path = f"{path}?warning={warning}"
    return RedirectResponse(path, 303)


def page(request: Request, name: str, error: str | None, **context):
    context.setdefault("message", None)
    context["error"] = context["message"] or ERRORS.get(error)
    context["warning"] = WARNINGS.get(request.query_params.get("warning"))
    context["provenance"] = PROVENANCE
    return templates.TemplateResponse(request, name, context)
