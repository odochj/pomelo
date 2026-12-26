"""The OpenID Connect provider: discovery, code exchange and ID token checks."""

import base64
import hashlib
import secrets
import time
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx
from joserfc import jwt
from joserfc.errors import BadSignatureError, JoseError
from joserfc.jwk import KeySet

# asymmetric only: never "none", and never an HMAC keyed with a public value
ALGORITHMS = (
    "RS256 RS384 RS512 PS256 PS384 PS512 ES256 ES384 ES512 EdDSA Ed25519".split()
)
LEEWAY = 60  # seconds of clock difference
REFETCH_SECONDS = 60  # the least time between fetches forced by a bad signature


class OIDCError(Exception):
    """A sign-in that cannot be trusted. The message never holds a secret."""


def secure_url(url: str) -> bool:
    """https, or plain http to this machine."""
    parts = urlsplit(url)
    return parts.scheme == "https" or (
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    )


def challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class _NoSingleKey(OIDCError):
    """A token with no kid, and not exactly one key to try."""


class Provider:
    def __init__(self, issuer: str, client_id: str, client_secret, redirect_url: str):
        self.issuer, self.client_id = issuer, client_id
        self.client_secret, self.redirect_url = client_secret, redirect_url
        self.http = httpx.Client(timeout=10)
        self._metadata = None
        self._keys = None
        self._refetched = None

    def _json(self, method: str, url: str, **kwargs) -> dict:
        try:
            response = self.http.request(method, url, **kwargs)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as error:
            # the class only: the request holds the client secret
            raise OIDCError(f"{url}: {type(error).__name__}") from None
        if not isinstance(body, dict):
            raise OIDCError(f"{url}: not a JSON object")
        return body

    def metadata(self) -> dict:
        # fetched on first use, so a provider that is down does not stop start-up
        if self._metadata is None:
            url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
            found = self._json("GET", url)
            if found.get("issuer") != self.issuer:
                raise OIDCError("discovery names a different issuer")
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not secure_url(str(found.get(name, ""))):
                    raise OIDCError(f"discovery has no usable {name}")
            self._metadata = found
        return self._metadata

    def authorization_url(
        self, state: str, nonce: str, verifier: str, scopes: str
    ) -> str:
        endpoint = self.metadata()["authorization_endpoint"]
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_url,
                "scope": scopes,
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge(verifier),
                "code_challenge_method": "S256",
            }
        )
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"

    def exchange(self, code: str, verifier: str) -> str:
        """Swap the code for an ID token, not yet checked."""
        metadata = self.metadata()
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_url,
            "code_verifier": verifier,
        }
        secret = self.client_secret.get_secret_value()
        methods = metadata.get(
            "token_endpoint_auth_methods_supported", ["client_secret_basic"]
        )
        auth = None
        if "client_secret_basic" in methods:
            auth = (quote_plus(self.client_id), quote_plus(secret))
        else:
            data |= {"client_id": self.client_id, "client_secret": secret}
        kwargs = {"data": data} | ({"auth": auth} if auth else {})
        token = self._json("POST", metadata["token_endpoint"], **kwargs).get("id_token")
        if not isinstance(token, str):
            raise OIDCError("no ID token in the token response")
        return token

    def _key_set(self, kid: str | None) -> KeySet:
        """The provider's keys, fetched again if this kid is new to us."""
        known = self._keys and (kid is None or any(k.kid == kid for k in self._keys))
        if not known:
            found = self._json("GET", self.metadata()["jwks_uri"])
            try:
                self._keys = KeySet.import_key_set(found)
            except (JoseError, ValueError, KeyError, TypeError):
                raise OIDCError("unreadable JWKS") from None
        return self._keys

    def _decode(self, id_token: str) -> dict:
        """The claims, if one of the keys held signed them."""

        def key(token):
            kid = token.headers().get("kid")
            keys = self._key_set(kid)
            if kid is None:
                if len(keys.keys) != 1:
                    raise _NoSingleKey("no kid, and more than one key")
                return keys.keys[0]
            return keys.get_by_kid(kid)

        return jwt.decode(id_token, key, algorithms=ALGORITHMS).claims

    def _may_refetch(self) -> bool:
        now = time.monotonic()
        if self._refetched is not None and now - self._refetched < REFETCH_SECONDS:
            return False
        self._refetched = now
        return True

    def claims(self, id_token: str, nonce: str) -> dict:
        """The claims of an ID token made for this login, or OIDCError."""
        try:
            try:
                claims = self._decode(id_token)
            except (BadSignatureError, _NoSingleKey):
                # the key may have been replaced under the same kid, or without one
                if not self._may_refetch():
                    raise
                self._keys = None
                claims = self._decode(id_token)
            jwt.JWTClaimsRegistry(
                leeway=LEEWAY,
                iss={"essential": True, "value": self.metadata()["issuer"]},
                aud={"essential": True, "value": self.client_id},
                exp={"essential": True},
                iat={"essential": True},
                sub={"essential": True},
                nonce={"essential": True, "value": nonce},
            ).validate(claims)
        except (JoseError, ValueError, KeyError, TypeError) as error:
            raise OIDCError(f"ID token refused: {type(error).__name__}") from None
        audience = claims["aud"]
        party = claims.get("azp")
        if party not in (None, self.client_id) or (
            isinstance(audience, list) and len(audience) > 1 and party is None
        ):
            raise OIDCError("ID token was made for another client")
        if not isinstance(claims["sub"], str) or not claims["sub"]:
            raise OIDCError("ID token has no subject")
        if not secrets.compare_digest(str(claims["nonce"]).encode(), nonce.encode()):
            raise OIDCError("ID token has the wrong nonce")
        return claims
