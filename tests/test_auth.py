"""Login, sessions and CSRF, against the fake provider."""

import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import OctKey
from starlette.routing import Mount

from pomelo import auth, headers, oidc
from pomelo.app import app
from pomelo.config import Settings
from tests.fake_oidc import (
    CLIENT_ID,
    CLIENT_SECRET,
    ISSUER,
    REDIRECT,
    FakeProvider,
    new_key,
)

SESSION_SECRET = "a-session-secret-of-at-least-32-characters"
BROWSER = {"accept": "text/html"}
ENV = {
    "POMELO_OIDC_ISSUER": ISSUER,
    "POMELO_OIDC_CLIENT_ID": CLIENT_ID,
    "POMELO_OIDC_CLIENT_SECRET": CLIENT_SECRET,
    "POMELO_OIDC_REDIRECT_URL": REDIRECT,
    "POMELO_SESSION_SECRET": SESSION_SECRET,
}


@pytest.fixture
def fake():
    return FakeProvider()


@pytest.fixture
def start(app_url, monkeypatch, tmp_path, fake):
    """start(**settings) -> a signed-out HTTPS client of an app using `fake`."""
    clients = []
    monkeypatch.chdir(tmp_path)  # no .env

    def make(**settings):
        monkeypatch.setenv("POMELO_POSTGRES_URL", app_url)
        for name, value in (ENV | settings).items():
            monkeypatch.setenv(name, value)
        client = TestClient(app, base_url="https://testserver", follow_redirects=False)
        client.__enter__()
        clients.append(client)
        app.state.oidc.http = httpx.Client(transport=httpx.MockTransport(fake.handle))
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def browser(start):
    return start()


def begin(client, fake, target="/"):
    """As far as the provider: the (code, state) it would send back."""
    response = client.get("/login", params={"next": target})
    assert response.status_code == 303
    return fake.authorize(response.headers["location"])


def finish(client, code, state):
    return client.get("/auth/callback", params={"code": code, "state": state})


def sign_in(client, fake, target="/"):
    response = finish(client, *begin(client, fake, target))
    assert response.status_code == 303, response.text
    return response


def token(client) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get("/").text)[1]


def signed_out(client) -> bool:
    return client.get("/").status_code == 401


def test_sign_in(browser, fake, db):
    response = sign_in(browser, fake, "/review?x=1")

    assert response.headers["location"] == "/review?x=1"
    cookies = response.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith(auth.SESSION_COOKIE + "="))
    for flag in ("Secure", "HttpOnly", "SameSite=lax", "Path=/", "Max-Age=604800"):
        assert flag in session
    assert "user_a" not in session  # only an id
    page = browser.get("/")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "Sign out" in page.text
    stored = db.execute("SELECT id_hash, sub FROM pantry.web_session").fetchall()
    assert [sub for _, sub in stored] == ["user_a"]
    assert stored[0][0] not in session


def test_the_lifetime_is_set_and_enforced(start, fake, db):
    browser = start(POMELO_SESSION_HOURS="2")
    response = sign_in(browser, fake)
    assert "Max-Age=7200" in response.headers["set-cookie"]
    db.execute("UPDATE pantry.web_session SET expires_at = now()")

    assert signed_out(browser)


def routes(found=None, prefix=""):
    """(method, path) for everything registered, hidden from the schema or not."""
    for route in app.routes if found is None else found:
        if router := getattr(route, "original_router", None):
            yield from routes(router.routes, prefix + route.include_context.prefix)
        elif isinstance(route, Mount):
            yield "GET", f"{prefix}{route.path}/app.css"
        else:  # a kind of route without these fails here, to be looked at
            path = re.sub(r"\{[^}]+\}", "1", prefix + route.path)
            for method in route.methods:
                yield method, path


def test_every_route_needs_a_session_except_the_listed_ones(browser):
    found = list(routes())
    assert {("GET", "/openapi.json"), ("POST", "/logout")} <= set(found)
    assert {("GET", "/static/app.css"), ("GET", "/auth/callback")} <= set(found)
    for method, path in found + [("GET", "/nowhere")]:
        if path in auth.PUBLIC:
            continue
        response = browser.request(method, path)
        assert response.status_code == 401, (method, path)
    assert browser.get("/health").status_code == 200
    assert auth.PUBLIC == ("/health", "/login", "/auth/callback")


def test_each_kind_of_request_is_turned_away_its_own_way(browser):
    page = browser.get("/review?a=b", headers=BROWSER)
    assert page.status_code == 303
    assert page.headers["location"] == "/login?next=%2Freview%3Fa%3Db"
    htmx = browser.get("/review", headers={"HX-Request": "true"})
    assert htmx.status_code == 401
    assert htmx.headers["HX-Redirect"] == "/login?next=%2Freview"
    posted = browser.post("/products", headers=BROWSER)
    assert posted.headers["location"] == "/login?next=%2F"
    api = browser.get("/review")
    assert api.status_code == 401 and api.json() == {"detail": "sign in first"}


@pytest.mark.parametrize("state", ["", "wrong", "é"])
def test_wrong_state(browser, fake, state):
    code, _ = begin(browser, fake)

    assert finish(browser, code, state).status_code == 400
    assert signed_out(browser)


def test_a_callback_nobody_started(browser, fake):
    code, state = begin(browser, fake)
    browser.cookies.clear()

    assert finish(browser, code, state).status_code == 400
    assert signed_out(browser)


def test_another_browsers_code_is_no_use(start, fake):
    browser = start()
    stolen, _ = begin(browser, fake)
    browser.cookies.clear()
    _, state = begin(browser, fake)  # my own login, their code: PKCE fails

    assert finish(browser, stolen, state).status_code == 400
    assert signed_out(browser)


def test_a_login_takes_too_long(browser, fake, monkeypatch):
    code, state = begin(browser, fake)
    later = time.time() + auth.LOGIN_SECONDS + 1
    monkeypatch.setattr(auth.time, "time", lambda: later)

    assert finish(browser, code, state).status_code == 400


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "another"},
        {"nonce": None},
        {"aud": "another-client"},
        {"aud": [CLIENT_ID, "another-client"]},
        {"azp": "another-client"},
        {"iss": "https://elsewhere.test"},
        {"exp": int(time.time()) - 600},
        {"exp": None},
        {"iat": None},
        {"sub": None},
        {"sub": ""},
    ],
    ids=str,
)
def test_bad_id_token_claims(browser, fake, claims):
    fake.claims |= claims

    response = finish(browser, *begin(browser, fake))

    assert response.status_code == 400
    assert signed_out(browser)


def test_a_key_the_provider_does_not_publish(browser, fake):
    fake.signer = new_key("unknown-kid")

    assert finish(browser, *begin(browser, fake)).status_code == 400
    assert signed_out(browser)


def test_a_forged_signature_under_a_known_kid(browser, fake):
    fake.signer = new_key(fake.key.kid)

    assert finish(browser, *begin(browser, fake)).status_code == 400


@pytest.mark.parametrize("alg", ["none", "HS256"])
def test_unsigned_and_hmac_tokens_are_refused(browser, fake, alg):
    claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "user_a"}
    if alg == "none":
        fake.id_token = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ1c2VyX2EifQ."
    else:
        key = OctKey.import_key(CLIENT_SECRET)
        fake.id_token = jwt.encode({"alg": alg}, claims, key)

    assert finish(browser, *begin(browser, fake)).status_code == 400


def test_new_keys_are_fetched_on_an_unknown_kid(browser, fake):
    sign_in(browser, fake)
    sign_in(browser, fake)
    assert fake.jwks_fetches == 1
    fake.key = new_key("key-2")
    fake.published = [fake.key]

    sign_in(browser, fake)

    assert fake.jwks_fetches == 2


def test_a_key_replaced_under_the_same_kid_is_fetched(browser, fake):
    sign_in(browser, fake)
    fake.key = new_key(fake.key.kid)
    fake.published = [fake.key]

    sign_in(browser, fake)

    assert fake.jwks_fetches == 2


@pytest.mark.parametrize("keys", [1, 2])
def test_tokens_without_a_kid(browser, fake, keys):
    fake.send_kid = False
    sign_in(browser, fake)
    fake.key = new_key("new")
    fake.published = [fake.key]
    sign_in(browser, fake)
    assert fake.jwks_fetches == 2

    fake.published = [new_key("other"), fake.key][-keys:]
    fake.signer = new_key("forger")
    assert finish(browser, *begin(browser, fake)).status_code == 400


def test_bad_signatures_cannot_make_it_fetch_often(browser, fake, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(oidc.time, "monotonic", lambda: now)
    sign_in(browser, fake)
    fake.signer = new_key(fake.key.kid)

    for _ in range(3):
        assert finish(browser, *begin(browser, fake)).status_code == 400
    assert fake.jwks_fetches == 2

    now += oidc.REFETCH_SECONDS
    assert finish(browser, *begin(browser, fake)).status_code == 400
    assert fake.jwks_fetches == 3


def assert_protected(response):
    for name, value in headers.SECURITY.items():
        assert response.headers.get_list(name) == [value], (response.url, name)


def test_every_response_carries_the_security_headers(browser, fake, monkeypatch):
    assert headers.SECURITY["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in headers.SECURITY["Content-Security-Policy"]
    assert_protected(browser.get("/health"))
    assert_protected(browser.get("/"))  # 401
    assert_protected(browser.get("/", headers=BROWSER))  # redirect
    assert_protected(browser.get("/login"))
    assert_protected(browser.get("/auth/callback"))  # 400
    sign_in(browser, fake)
    assert_protected(browser.get("/"))
    assert_protected(browser.get("/static/app.css"))
    assert_protected(browser.get("/nowhere"))
    assert_protected(browser.post("/products"))  # 403


def test_a_crash_carries_the_security_headers(start, fake, monkeypatch):
    browser = start()
    sign_in(browser, fake)
    crashing = TestClient(
        app, base_url="https://testserver", raise_server_exceptions=False
    )
    crashing.cookies = browser.cookies
    monkeypatch.setattr(app.state, "expiry_days", "not a number")
    monkeypatch.setattr("pomelo.stock.review_queue", lambda *a: 1 / 0)

    response = crashing.get("/review")

    assert response.status_code == 500
    assert_protected(response)


def test_no_redirect_to_add_or_drop_a_slash(browser, fake):
    sign_in(browser, fake)
    proxied = {"X-Forwarded-Proto": "https", "accept": "text/html"}
    for method, path in routes():
        other = path.rstrip("/") if path.endswith("/") else path + "/"
        if not other:
            continue
        response = browser.request(method, other, headers=proxied)
        location = response.headers.get("location", "/")
        assert response.status_code not in (307, 308), (method, other)
        assert location.startswith("/") or location.startswith("https://"), other


def test_discovery_must_name_the_configured_issuer(start, fake):
    browser = start(POMELO_OIDC_ISSUER=ISSUER + "/")

    assert browser.get("/login").status_code == 502


@pytest.mark.parametrize("cookie", ["session", "login"])
def test_a_tampered_cookie(browser, fake, cookie):
    name = auth.SESSION_COOKIE if cookie == "session" else auth.LOGIN_COOKIE
    if cookie == "session":
        sign_in(browser, fake)
    else:
        code, state = begin(browser, fake)
    value, mac = browser.cookies[name].rsplit(".", 1)
    browser.cookies.clear()
    flipped = ("0" if mac[0] != "0" else "1") + mac[1:]
    browser.cookies.set(name, f"{value}.{flipped}")

    if cookie == "session":
        assert signed_out(browser)
    else:
        assert finish(browser, code, state).status_code == 400


def test_the_session_id_from_before_sign_in_is_not_kept(browser, fake, db):
    sign_in(browser, fake)
    old = browser.cookies[auth.SESSION_COOKIE]

    sign_in(browser, fake)

    assert browser.cookies[auth.SESSION_COOKIE] != old
    assert db.execute("SELECT count(*) FROM pantry.web_session").fetchone()[0] == 1


def add(client, name="Oats", headers=None, **field):
    data = {"name": name, "unit": "g", "default_location_id": 1} | field
    return client.post("/products", data=data, headers=headers or {})


def count(db):
    return db.execute("SELECT count(*) FROM pantry.product").fetchone()[0]


def test_csrf_token_as_field_or_header(browser, fake, db):
    sign_in(browser, fake)
    good = token(browser)

    assert add(browser, "a", csrf_token=good).status_code == 303
    assert add(browser, "b", headers={"X-CSRF-Token": good}).status_code == 303
    files = {"f": ("x.txt", b"x")}
    multipart = browser.post("/products", data={"csrf_token": good}, files=files)
    assert multipart.status_code != 403
    assert count(db) == 2


def test_csrf_missing_or_wrong(browser, fake, db):
    sign_in(browser, fake)
    good = token(browser)

    assert add(browser).status_code == 403
    assert add(browser, csrf_token="wrong").status_code == 403
    assert add(browser, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    # a wrong header is not rescued by the field
    both = add(browser, headers={"X-CSRF-Token": "wrong"}, csrf_token=good)
    assert both.status_code == 403
    assert add(browser, csrf_token="x" * auth.MAX_FORM).status_code == 403
    assert count(db) == 0


def test_every_htmx_request_needs_the_token(browser, fake):
    sign_in(browser, fake)
    htmx = {"HX-Request": "true"}

    refused = browser.get("/review", headers=htmx)
    assert refused.status_code == 403
    assert refused.headers["HX-Refresh"] == "true"
    right = htmx | {"X-CSRF-Token": token(browser)}
    assert browser.get("/review", headers=right).status_code == 200


def test_another_sessions_token_is_wrong(browser, fake, db):
    sign_in(browser, fake)
    first = token(browser)
    sign_in(browser, fake)

    assert add(browser, csrf_token=first).status_code == 403


def test_every_form_and_htmx_carry_the_token():
    templates = Path(auth.__file__).parent / "templates"
    for path in templates.glob("*.html"):
        text = path.read_text()
        forms = text.count("<form")
        assert text.count('name="csrf_token"') == forms, path.name
    assert "X-CSRF-Token" in (templates / "base.html").read_text()


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.test/",
        "//evil.test",
        "///evil.test",
        "/\\evil.test",
        "\\\\evil.test",
        "/\t/evil.test",
        "/\n/evil.test",
        " //evil.test",
        "javascript:alert(1)",
        "evil.test",
        "/login?next=//evil.test",
        "/logout",
        "/" + "a" * 600,
        "",
    ],
)
def test_no_open_redirect(browser, fake, target):
    assert sign_in(browser, fake, target).headers["location"] == "/"


def test_logout(browser, fake, db):
    sign_in(browser, fake)
    cookie = browser.cookies[auth.SESSION_COOKIE]
    assert browser.post("/logout").status_code == 403  # no token
    assert browser.get("/logout").status_code == 405

    response = browser.post("/logout", data={"csrf_token": token(browser)})

    target = urlsplit(response.headers["location"])
    assert f"{target.netloc}{target.path}" == "id.test/end-session"
    query = parse_qs(target.query)
    assert query["post_logout_redirect_uri"] == ["https://testserver/login"]
    assert query["client_id"] == [CLIENT_ID] and query["id_token_hint"]
    assert auth.SESSION_COOKIE not in browser.cookies
    browser.cookies.set(auth.SESSION_COOKIE, cookie)  # a kept copy is dead too
    assert signed_out(browser)


def test_logout_without_an_end_session_endpoint(browser, fake):
    fake.end_session = False
    sign_in(browser, fake)

    response = browser.post("/logout", data={"csrf_token": token(browser)})

    assert response.status_code == 200 and "Signed out" in response.text
    assert signed_out(browser)


PERSON = {
    "email": "User_A@example.test",
    "email_verified": True,
    "groups": ["household"],
}


@pytest.mark.parametrize(
    "allow,claims,status",
    [
        ({}, {}, 303),
        ({"SUBJECTS": "user_b, user_a"}, {}, 303),
        ({"SUBJECTS": "user_b"}, {}, 403),
        ({"EMAILS": "user_a@example.test"}, PERSON, 303),
        ({"EMAILS": "user_b@example.test"}, PERSON, 403),
        ({"EMAILS": "user_a@example.test"}, PERSON | {"email_verified": False}, 403),
        ({"GROUPS": "admins,household"}, PERSON, 303),
        ({"GROUPS": "admins"}, PERSON, 403),
        ({"GROUPS": "household"}, {"groups": "household"}, 403),
        ({"SUBJECTS": "user_b", "GROUPS": "household"}, PERSON, 303),
    ],
)
def test_allow_list(start, fake, allow, claims, status):
    browser = start(**{f"POMELO_OIDC_ALLOWED_{k}": v for k, v in allow.items()})
    fake.claims |= claims

    response = finish(browser, *begin(browser, fake))

    assert response.status_code == status
    assert signed_out(browser) is (status != 303)


def test_a_narrower_list_ends_open_sessions(browser, fake, monkeypatch):
    sign_in(browser, fake)
    monkeypatch.setattr(app.state.settings, "OIDC_ALLOWED_SUBJECTS", "user_b")

    assert signed_out(browser)


def test_groups_are_asked_for_only_when_restricted(start):
    plain = start().get("/login").headers["location"]
    grouped = start(POMELO_OIDC_ALLOWED_GROUPS="a").get("/login").headers["location"]

    assert parse_qs(urlsplit(plain).query)["scope"] == ["openid profile email"]
    assert parse_qs(urlsplit(grouped).query)["scope"] == ["openid profile email groups"]


@pytest.fixture
def settings_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("POMELO_POSTGRES_URL", "postgresql://localhost/home")
    return monkeypatch


def refused(match) -> str:
    with pytest.raises(ValueError, match=match) as error:
        Settings()
    assert CLIENT_SECRET not in str(error.value)
    assert SESSION_SECRET not in str(error.value)
    return str(error.value)


@pytest.mark.parametrize("name", ENV)
def test_it_will_not_start_without_a_login_setting(settings_env, name):
    settings_env.delenv(name)

    refused(name)


@pytest.mark.parametrize(
    "name,value",
    [
        ("POMELO_SESSION_SECRET", "s" * 31),
        ("POMELO_OIDC_ISSUER", "http://id.test"),
        ("POMELO_OIDC_REDIRECT_URL", "http://pomelo.test/auth/callback"),
        ("POMELO_OIDC_REDIRECT_URL", "https://pomelo.test/callback"),
    ],
)
def test_it_will_not_start_with_a_weak_setting(settings_env, name, value):
    settings_env.setenv(name, value)

    refused(name)


def test_secrets_are_not_shown(settings_env):
    settings = Settings()

    assert CLIENT_SECRET not in repr(settings) + str(settings.model_dump())
    assert SESSION_SECRET not in repr(settings) + str(settings.model_dump())
    assert settings.AUTH_DISABLED is False  # never the default


@pytest.mark.parametrize(
    "name",
    [
        "POMELO_OIDC_ISSUER",
        "POMELO_OIDC_CLIENT_ID",
        "POMELO_OIDC_CLIENT_SECRET",
        "POMELO_OIDC_REDIRECT_URL",
        "POMELO_OIDC_SCOPES",
        "POMELO_OIDC_ALLOWED_GROUPS",
    ],
)
def test_auth_cannot_be_disabled_beside_login_settings(settings_env, name):
    for other in ENV:
        settings_env.delenv(other)
    settings_env.setenv("POMELO_AUTH_DISABLED", "true")
    settings_env.setenv(name, "x")

    refused(name)


@pytest.mark.parametrize("name", ["SUBJECTS", "EMAILS", "GROUPS"])
@pytest.mark.parametrize("value", [",", "   ", " , ,"])
def test_an_allow_list_naming_nobody_is_refused(settings_env, name, value):
    settings_env.setenv(f"POMELO_OIDC_ALLOWED_{name}", value)

    refused(f"POMELO_OIDC_ALLOWED_{name}")


@pytest.mark.parametrize("subjects,warned", [(None, True), ("user_a", False)])
def test_an_open_door_is_warned_about(start, caplog, subjects, warned):
    start(**({"POMELO_OIDC_ALLOWED_SUBJECTS": subjects} if subjects else {}))

    assert ("any account at the issuer can sign in" in caplog.text) is warned


def test_auth_disabled_warns_loudly(app_url, monkeypatch, tmp_path, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POMELO_POSTGRES_URL", app_url)
    monkeypatch.setenv("POMELO_AUTH_DISABLED", "true")

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.post("/products").status_code == 403  # CSRF still applies

    assert "NO LOGIN" in caplog.text


def test_the_client_secret_is_not_logged(start, fake, caplog):
    browser = start(POMELO_OIDC_CLIENT_SECRET="wrong-" + CLIENT_SECRET)
    caplog.set_level("DEBUG")

    assert finish(browser, *begin(browser, fake)).status_code == 400
    assert "sign-in refused" in caplog.text
    assert CLIENT_SECRET not in caplog.text
