"""An OpenID Connect provider that lives in the test process: discovery, JWKS,
authorize and token, with real signatures."""

import base64
import hashlib
import secrets
import time
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey


def s256(verifier: str) -> str:
    """RFC 7636, written out here so the app's own version is checked against it."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode().replace("=", "")


ISSUER = "https://id.test"
CLIENT_ID = "pomelo-test"
CLIENT_SECRET = "client-secret-that-must-not-leak"
REDIRECT = "https://testserver/auth/callback"


def new_key(kid: str) -> RSAKey:
    return RSAKey.generate_key(2048, {"kid": kid, "use": "sig", "alg": "RS256"})


class FakeProvider:
    def __init__(self):
        self.key = new_key("key-1")
        self.published = [self.key]
        self.claims = {"sub": "user_a"}  # tests add to or override these
        self.end_session = True
        self.issued = {}  # code -> the authorisation request
        self.jwks_fetches = 0
        self.signer = None  # sign with a key other than the current one
        self.id_token = None  # or hand out exactly this
        self.send_kid = True

    def authorize(self, url: str) -> tuple[str, str]:
        """What the provider's sign-in page does: the (code, state) to send back."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{ISSUER}/authorize"
        asked = dict(parse_qsl(parts.query))
        assert asked["response_type"] == "code"
        assert asked["client_id"] == CLIENT_ID
        assert asked["redirect_uri"] == REDIRECT
        assert asked["code_challenge_method"] == "S256"
        assert "openid" in asked["scope"].split()
        code = secrets.token_urlsafe(16)
        self.issued[code] = asked
        return code, asked["state"]

    def sign(self, claims: dict) -> str:
        key = self.signer or self.key
        header = {"alg": "RS256"} | ({"kid": key.kid} if self.send_kid else {})
        return jwt.encode(header, claims, key)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            found = {
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/token",
                "jwks_uri": f"{ISSUER}/jwks",
            }
            if self.end_session:
                found["end_session_endpoint"] = f"{ISSUER}/end-session"
            return httpx.Response(200, json=found)
        if path == "/jwks":
            self.jwks_fetches += 1
            keys = KeySet(self.published).as_dict(private=False)
            return httpx.Response(200, json=keys)
        assert path == "/token"
        expected = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        if request.headers.get("authorization") != f"Basic {expected}":
            return httpx.Response(401, json={"error": "invalid_client"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        asked = self.issued.pop(form["code"], None)  # a code works once
        if (
            asked is None
            or form["redirect_uri"] != REDIRECT
            or s256(form["code_verifier"]) != asked["code_challenge"]
        ):
            return httpx.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "nonce": asked["nonce"],
        } | self.claims
        claims = {k: v for k, v in claims.items() if v is not None}
        token = self.id_token or self.sign(claims)
        return httpx.Response(200, json={"id_token": token, "token_type": "Bearer"})
