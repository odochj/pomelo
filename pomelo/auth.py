"""Login: every route but the few in PUBLIC needs a session, and every change
needs that session's CSRF token."""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from urllib.parse import urlencode, urlsplit

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from pomelo.oidc import OIDCError, secure_url

SESSION_COOKIE = "__Host-pomelo_session"
LOGIN_COOKIE = "__Host-pomelo_login"
LOGIN_SECONDS = 600
PUBLIC = ("/health", "/login", "/auth/callback")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
MAX_FORM = 1_000_000  # bytes read in search of a token

log = logging.getLogger("pomelo")
router = APIRouter()


def sign(secret: str, purpose: str, value: str) -> str:
    mac = hmac.new(secret.encode(), f"{purpose}:{value}".encode(), hashlib.sha256)
    return f"{value}.{mac.hexdigest()}"


def unsign(secret: str, purpose: str, signed: str) -> str | None:
    value = signed.rpartition(".")[0]
    good = sign(secret, purpose, value)
    return value if value and same(signed, good) else None


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def return_path(path: str | None) -> str:
    """`path` if it can only lead to a page of this app, else "/"."""
    if (
        not path
        or len(path) > 512
        or not path.startswith("/")
        or path.startswith("//")
        # browsers read "\" as "/" and drop tabs and newlines
        or "\\" in path
        or not all("!" <= c <= "~" for c in path)
        or urlsplit(path).path in ("/login", "/logout", "/auth/callback")
    ):
        return "/"
    return path


def _digest(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


def _session_id(request: Request) -> str | None:
    secret = request.app.state.settings.session_secret
    return unsign(secret, "session", request.cookies.get(SESSION_COOKIE, ""))


def allowed(settings, user: dict) -> bool:
    subjects, emails, groups = settings.allowed
    if not (subjects or emails or groups):
        return True
    return (
        user["sub"] in subjects
        or (user["email"] or "").lower() in emails
        or bool(groups.intersection(user["groups"]))
    )


def _find_session(request: Request) -> dict | None:
    if (session_id := _session_id(request)) is None:
        return None
    with psycopg.connect(request.app.state.url, connect_timeout=5) as conn:
        row = conn.execute(
            "SELECT sub, email, groups, csrf_token, id_token FROM pantry.web_session"
            " WHERE id_hash = %s AND expires_at > now()",
            [_digest(session_id)],
        ).fetchone()
    if row is None:
        return None
    user = dict(zip(("sub", "email", "groups", "csrf", "id_token"), row))
    # checked each time, so a narrower list applies to sessions already open
    return user if allowed(request.app.state.settings, user) else None


def _end_session(conn, request: Request) -> None:
    if session_id := _session_id(request):
        conn.execute(
            "DELETE FROM pantry.web_session WHERE id_hash = %s", [_digest(session_id)]
        )


def _set_cookie(response: Response, name: str, value: str, seconds: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=seconds,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _clear_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


def _message(text: str, status: int) -> HTMLResponse:
    # fixed text only: nothing from the request is put on the page
    return HTMLResponse(
        f'<!doctype html><title>Pantry</title><p>{text}</p><p><a href="/login">'
        "Sign in</a></p>",
        status,
    )


def _unauthenticated(request: Request) -> Response:
    target = request.url.path
    if request.url.query:
        target += "?" + request.url.query
    if request.method not in SAFE_METHODS:
        target = "/"
    login = "/login?" + urlencode({"next": return_path(target)})
    if "hx-request" in request.headers:
        return Response(status_code=401, headers={"HX-Redirect": login})
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(login, 303)
    return JSONResponse({"detail": "sign in first"}, 401)


class Guard:
    """ASGI middleware, so that a new route is closed unless listed in PUBLIC."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return  # there are no websockets
        if scope["path"] in PUBLIC:
            return await self.app(scope, receive, send)

        request = Request(scope, receive)
        state = request.app.state
        if state.settings.auth_disabled:
            user = {"csrf": state.dev_csrf}
        else:
            try:
                user = await run_in_threadpool(_find_session, request)
            except psycopg.Error:
                response = JSONResponse({"status": "database unavailable"}, 503)
                return await response(scope, receive, send)
            if user is None:
                return await _unauthenticated(request)(scope, receive, send)

        if request.method not in SAFE_METHODS or "hx-request" in request.headers:
            token = request.headers.get("x-csrf-token")
            if token is None and request.method not in SAFE_METHODS:
                token, receive = await _form_token(scope, receive)
            if not isinstance(token, str) or not same(token, user["csrf"]):
                # a page left open across a new sign-in reloads and gets the token
                response = JSONResponse(
                    {"detail": "missing or wrong CSRF token"},
                    403,
                    headers={"HX-Refresh": "true"},
                )
                return await response(scope, receive, send)

        scope.setdefault("state", {}).update(
            csrf=user["csrf"], signed_in=not state.settings.auth_disabled
        )

        async def send_private(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message.get("headers", []),
                    (b"cache-control", b"no-store"),
                ]
            await send(message)

        await self.app(scope, receive, send_private)


async def _form_token(scope, receive):
    """The token from a form body, and a `receive` that replays the body."""
    body, more = b"", True
    while more and len(body) <= MAX_FORM:
        message = await receive()
        if message["type"] != "http.request":
            break
        body += message.get("body", b"")
        more = message.get("more_body", False)

    def replay():
        messages = [{"type": "http.request", "body": body, "more_body": False}]

        async def next_message():
            return messages.pop() if messages else await receive()

        return next_message

    if more or len(body) > MAX_FORM:
        return None, replay()
    try:
        form = await Request(scope, replay()).form()
    except Exception:  # an unreadable body has no token
        return None, replay()
    return form.get("csrf_token"), replay()


@router.get("/login")
def login(request: Request, next: str | None = None):
    state = request.app.state
    if state.settings.auth_disabled:
        return RedirectResponse(return_path(next), 303)
    started = {
        "state": secrets.token_urlsafe(32),
        "nonce": secrets.token_urlsafe(32),
        "verifier": secrets.token_urlsafe(48),
        "next": return_path(next),
        "expires": int(time.time()) + LOGIN_SECONDS,
    }
    try:
        url = state.oidc.authorization_url(
            started["state"],
            started["nonce"],
            started["verifier"],
            state.settings.scopes,
        )
    except OIDCError as error:
        log.warning("sign-in could not start: %s", error)
        return _message("The sign-in service cannot be reached.", 502)
    response = RedirectResponse(url, 303)
    payload = base64.urlsafe_b64encode(json.dumps(started).encode()).decode()
    signed = sign(state.settings.session_secret, "login", payload)
    _set_cookie(response, LOGIN_COOKIE, signed, LOGIN_SECONDS)
    return response


def _started_login(request: Request) -> dict | None:
    secret = request.app.state.settings.session_secret
    payload = unsign(secret, "login", request.cookies.get(LOGIN_COOKIE, ""))
    if payload is None:
        return None
    started = json.loads(base64.urlsafe_b64decode(payload))
    return started if started["expires"] > time.time() else None


@router.get("/auth/callback")
def callback(request: Request, code: str = "", state: str = ""):
    app = request.app.state
    if app.settings.auth_disabled:
        return RedirectResponse("/", 303)
    started = _started_login(request)
    if started is None or not code or not same(state, started["state"]):
        return _message("That sign-in did not work or took too long.", 400)
    try:
        id_token = app.oidc.exchange(code, started["verifier"])
        claims = app.oidc.claims(id_token, started["nonce"])
    except OIDCError as error:
        log.warning("sign-in refused: %s", error)
        response = _message("That sign-in could not be verified.", 400)
        _clear_cookie(response, LOGIN_COOKIE)
        return response

    email, groups = claims.get("email"), claims.get("groups")
    user = {
        "sub": claims["sub"],
        "email": email if claims.get("email_verified") is True else None,
        "groups": [g for g in groups if isinstance(g, str)]
        if isinstance(groups, list)
        else [],
    }
    if not allowed(app.settings, user):
        response = _message("This account may not use this app.", 403)
        _clear_cookie(response, LOGIN_COOKIE)
        return response

    session_id = secrets.token_urlsafe(32)  # always new: none can be planted
    seconds = app.settings.session_seconds
    with psycopg.connect(app.url, connect_timeout=5) as conn:
        _end_session(conn, request)
        conn.execute("DELETE FROM pantry.web_session WHERE expires_at <= now()")
        conn.execute(
            "INSERT INTO pantry.web_session (id_hash, sub, email, groups,"
            "  csrf_token, id_token, expires_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))",
            [
                _digest(session_id),
                user["sub"],
                user["email"],
                user["groups"],
                secrets.token_urlsafe(32),
                id_token,
                seconds,
            ],
        )
    response = RedirectResponse(return_path(started["next"]), 303)
    signed = sign(app.settings.session_secret, "session", session_id)
    _set_cookie(response, SESSION_COOKIE, signed, seconds)
    _clear_cookie(response, LOGIN_COOKIE)
    return response


@router.post("/logout")
def logout(request: Request):
    app = request.app.state
    if app.settings.auth_disabled:
        return RedirectResponse("/", 303)
    user = _find_session(request)
    with psycopg.connect(app.url, connect_timeout=5) as conn:
        _end_session(conn, request)
    try:
        endpoint = app.oidc.metadata().get("end_session_endpoint")
    except OIDCError:
        endpoint = None
    if user and isinstance(endpoint, str) and secure_url(endpoint):
        redirect = urlsplit(app.oidc.redirect_url)
        query = urlencode(
            {
                "id_token_hint": user["id_token"],
                "client_id": app.oidc.client_id,
                "post_logout_redirect_uri": f"{redirect.scheme}://{redirect.netloc}"
                "/login",
            }
        )
        separator = "&" if "?" in endpoint else "?"
        response = RedirectResponse(f"{endpoint}{separator}{query}", 303)
    else:
        response = _message("Signed out of the pantry.", 200)
    _clear_cookie(response, SESSION_COOKIE)
    return response
