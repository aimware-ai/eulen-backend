"""One server that answers as Google, Apple, Facebook, Microsoft, X and Cloudflare Turnstile.

Each candidate identity provider is made to reach this server through the *real* hostnames
(a network alias plus a trusted CA), so the provider code under test is the candidate's own,
unmodified connector. Behaviour follows each provider's published documentation; where a
quirk matters to a relying party it is reproduced rather than smoothed over:

- **Google** — OpenID Connect with discovery, `email_verified` as a JSON boolean, a `userinfo`
  endpoint, and `at_hash` in the ID token (`developers.google.com/identity/openid-connect`).
- **Apple** — `response_mode=form_post`; the client secret is a JWT signed ES256 with the team's
  key and is sent as a **body** parameter (a request that authenticates only with HTTP Basic is
  refused); `email_verified` and `is_private_email` arrive as the *strings* `"true"`/`"false"`
  (`developer.apple.com/documentation/sign_in_with_apple`).
- **Facebook** — plain OAuth 2.0 with no ID token and no verification flag at all; the profile is
  a Graph `me` call, optionally with an `appsecret_proof` that is checked when present
  (`developers.facebook.com/docs/graph-api/reference/user`).
- **Microsoft** — v2.0 endpoints, an issuer that carries the tenant id, an ID token whose `email`
  claim is optional and which has **no** `email_verified`, plus a Graph `me` profile
  (`learn.microsoft.com/entra/identity-platform/id-token-claims-reference`).
- **X** — OAuth 2.0 authorization code with PKCE **required**, a `data` envelope on `users/me`,
  and an email only when the `users.email` scope was granted (`confirmed_email`); the legacy
  OAuth 1.0a handshake is served too, because some candidates still implement that one
  (`docs.x.com/fundamentals/authentication`).
- **Turnstile** — `siteverify` (`developers.cloudflare.com/turnstile`).

A test queues the identity the next sign-in at a provider will assert, with optional faults
(`bad_signature`, `wrong_aud`, `wrong_iss`, `expired`, `nonce_mismatch`), over a plain-HTTP control
port. Every request the mock receives is logged, so the evidence for what a candidate actually sent
(PKCE, client authentication style, API version in the path) is the mock's own record.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import ssl
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from tools.identity_bakeoff.pki import APPLE_PUBLIC_KEY_FILE, APPLE_TEAM_ID

logger = logging.getLogger("identity_bakeoff.mock")

GOOGLE_HOSTS: Final = (
    "accounts.google.com",
    "oauth2.googleapis.com",
    "www.googleapis.com",
    "openidconnect.googleapis.com",
)
APPLE_HOSTS: Final = ("appleid.apple.com", "account.apple.com")
FACEBOOK_HOSTS: Final = ("www.facebook.com", "graph.facebook.com", "m.facebook.com")
MICROSOFT_HOSTS: Final = ("login.microsoftonline.com", "graph.microsoft.com")
X_HOSTS: Final = ("twitter.com", "api.twitter.com", "x.com", "api.x.com")
TURNSTILE_HOSTS: Final = ("challenges.cloudflare.com",)
ALL_HOSTS: Final = (
    *GOOGLE_HOSTS,
    *APPLE_HOSTS,
    *FACEBOOK_HOSTS,
    *MICROSOFT_HOSTS,
    *X_HOSTS,
    *TURNSTILE_HOSTS,
)

PROVIDER_OF_HOST: Final[dict[str, str]] = {
    **dict.fromkeys(GOOGLE_HOSTS, "google"),
    **dict.fromkeys(APPLE_HOSTS, "apple"),
    **dict.fromkeys(FACEBOOK_HOSTS, "facebook"),
    **dict.fromkeys(MICROSOFT_HOSTS, "microsoft"),
    **dict.fromkeys(X_HOSTS, "x"),
    **dict.fromkeys(TURNSTILE_HOSTS, "turnstile"),
}

MICROSOFT_CONSUMER_TENANT: Final = "9188040d-6c67-4c5b-b112-36a304b66dad"
SECRETS: Final[dict[str, str]] = {
    "google": "mock-secret-google",
    "facebook": "mock-secret-facebook",
    "microsoft": "mock-secret-microsoft",
    "x": "mock-secret-x",
}
_ID_TOKEN_TTL: Final = 3600


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _at_hash(access_token: str) -> str:
    digest = hashlib.sha256(access_token.encode()).digest()
    return _b64(digest[: len(digest) // 2])


class Response:
    """What a route returns: a status, headers and a body."""

    def __init__(
        self,
        status: int = 200,
        body: bytes | str = b"",
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.body = body.encode() if isinstance(body, str) else body
        self.headers = {"Content-Type": content_type, **(headers or {})}

    @staticmethod
    def json(payload: Any, status: int = 200) -> Response:
        return Response(status, json.dumps(payload))

    @staticmethod
    def redirect(location: str) -> Response:
        return Response(302, b"", "text/plain", {"Location": location})


class Request:
    """A parsed inbound request, independent of the HTTP server that received it."""

    def __init__(
        self,
        host: str,
        method: str,
        path: str,
        query: dict[str, str],
        form: dict[str, str],
        headers: dict[str, str],
    ) -> None:
        self.host = host
        self.method = method
        self.path = path
        self.query = query
        self.form = form
        self.headers = headers

    @property
    def params(self) -> dict[str, str]:
        """Query and form parameters together; OAuth endpoints accept either."""
        return {**self.query, **self.form}

    @property
    def bearer(self) -> str | None:
        header = self.headers.get("authorization", "")
        return header[7:] if header.lower().startswith("bearer ") else None

    @property
    def basic(self) -> tuple[str, str] | None:
        header = self.headers.get("authorization", "")
        if not header.lower().startswith("basic "):
            return None
        try:
            decoded = base64.b64decode(header[6:]).decode()
        except ValueError:
            return None
        user, _, password = decoded.partition(":")
        return user, password


class Mock:
    """The provider behaviours and their shared state."""

    def __init__(self, certificate_directory: Path) -> None:
        self._lock = threading.Lock()
        self._queued: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
        self._codes: dict[str, dict[str, Any]] = {}
        self._access: dict[str, dict[str, Any]] = {}
        self._oauth1_requests: dict[str, dict[str, Any]] = {}
        self._log: list[dict[str, Any]] = []
        self._signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._forged = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._kid = "mock-key-1"
        self._apple_public = (certificate_directory / APPLE_PUBLIC_KEY_FILE).read_bytes()

    # ------------------------------------------------------------------ control plane

    def queue_identity(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._queued[str(payload["provider"])].append(payload)

    def reset(self) -> None:
        with self._lock:
            self._queued.clear()
            self._codes.clear()
            self._access.clear()
            self._oauth1_requests.clear()

    def log_since(self, index: int) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._log[index:])

    def _record(self, request: Request, status: int, **extra: Any) -> None:
        entry = {
            "t": round(time.time(), 3),
            "host": request.host,
            "method": request.method,
            "path": request.path,
            "query": sorted(request.query),
            "form": sorted(request.form),
            "status": status,
            "basic_auth": request.basic is not None,
            "bearer": request.bearer is not None,
            **extra,
        }
        with self._lock:
            self._log.append(entry)

    def _next_identity(self, provider: str) -> dict[str, Any] | None:
        with self._lock:
            queue = self._queued[provider]
            return queue.popleft() if queue else None

    # ------------------------------------------------------------------ tokens

    def _jwks(self) -> dict[str, Any]:
        key = jwt.algorithms.RSAAlgorithm.to_jwk(self._signing.public_key(), as_dict=True)
        return {"keys": [{**key, "kid": self._kid, "use": "sig", "alg": "RS256"}]}

    def _id_token(
        self,
        *,
        issuer: str,
        audience: str,
        claims: dict[str, Any],
        nonce: str | None,
        faults: list[str],
        access_token: str | None,
        forged: dict[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": "https://wrong-issuer.invalid" if "wrong_iss" in faults else issuer,
            "aud": "someone-else" if "wrong_aud" in faults else audience,
            "iat": now - 7200 if "expired" in faults else now,
            "exp": now - 3600 if "expired" in faults else now + _ID_TOKEN_TTL,
            **claims,
        }
        if access_token is not None:
            payload["at_hash"] = _at_hash(access_token)
        if faults and forged:
            # A forged token asserts someone else: a candidate that *used* it is exposed.
            payload.update(forged)
        if nonce is not None:
            payload["nonce"] = (
                "not-the-nonce-that-was-sent" if "nonce_mismatch" in faults else nonce
            )
        key = self._forged if "bad_signature" in faults else self._signing
        return jwt.encode(payload, key, algorithm="RS256", headers={"kid": self._kid})

    # ------------------------------------------------------------------ routing

    def handle(self, request: Request) -> Response:
        provider = PROVIDER_OF_HOST.get(request.host)
        extra: dict[str, Any] = {}
        try:
            if provider is None:
                response = Response.json({"error": "unknown_host", "host": request.host}, 404)
            else:
                handler = getattr(self, f"_route_{provider}")
                response = handler(request, extra)
        except Exception as error:
            logger.exception("route failed")
            response = Response.json({"error": "mock_failure", "detail": repr(error)}, 500)
        self._record(request, response.status, provider=provider, **extra)
        return response

    # ------------------------------------------------------------------ shared OAuth plumbing

    def _issue_code(
        self, provider: str, request: Request, extra: dict[str, Any], *, require_pkce: bool = False
    ) -> tuple[str | None, dict[str, Any] | None, Response | None]:
        params = request.params
        redirect_uri = params.get("redirect_uri", "")
        challenge = params.get("code_challenge")
        extra["pkce"] = challenge is not None
        extra["pkce_method"] = params.get("code_challenge_method")
        extra["scope"] = params.get("scope")
        extra["nonce_sent"] = "nonce" in params
        extra["response_mode"] = params.get("response_mode")
        if require_pkce and not challenge:
            return (
                None,
                None,
                Response.redirect(
                    f"{redirect_uri}?"
                    + urlencode(
                        {
                            "error": "invalid_request",
                            "error_description": "code_challenge required",
                            "state": params.get("state", ""),
                        }
                    )
                ),
            )
        identity = self._next_identity(provider)
        if identity is None:
            return None, None, Response.json({"error": "no_identity_queued"}, 500)
        code = secrets.token_urlsafe(24)
        record = {
            "provider": provider,
            "client_id": params.get("client_id", ""),
            "redirect_uri": redirect_uri,
            "state": params.get("state"),
            "nonce": params.get("nonce"),
            "challenge": challenge,
            "method": params.get("code_challenge_method", "plain"),
            "identity": identity,
            "used": False,
        }
        with self._lock:
            self._codes[code] = record
        return code, record, None

    def _callback(
        self,
        record: dict[str, Any],
        code: str,
        mode: str | None,
        front_channel: dict[str, str] | None = None,
    ) -> Response:
        query = {"code": code, **(front_channel or {})}
        if record["state"] is not None:
            query["state"] = record["state"]
        if mode == "form_post":
            fields = dict(query)
            if record["provider"] == "apple":
                fields["user"] = json.dumps(
                    {
                        "name": {"firstName": "Ada", "lastName": "Lovelace"},
                        "email": record["identity"].get("email", ""),
                    }
                )
            inputs = "".join(
                f'<input type="hidden" name="{html.escape(k)}" '
                f'value="{html.escape(v, quote=True)}">'
                for k, v in fields.items()
            )
            page = (
                '<html><body><form method="post" '
                f'action="{html.escape(record["redirect_uri"], quote=True)}">'
                f"{inputs}</form></body></html>"
            )
            return Response(200, page, "text/html")
        separator = "&" if "?" in record["redirect_uri"] else "?"
        return Response.redirect(f"{record['redirect_uri']}{separator}{urlencode(query)}")

    def _redeem(
        self, provider: str, request: Request, extra: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, Response | None]:
        """Validate a token request and consume its one-time code."""
        params = request.params
        code = params.get("code", "")
        with self._lock:
            record = self._codes.get(code)
        extra["grant_type"] = params.get("grant_type")
        extra["client_auth"] = (
            "basic" if request.basic else "post" if "client_secret" in params else "none"
        )
        extra["verifier_sent"] = "code_verifier" in params
        grant = params.get("grant_type") or ("authorization_code" if provider == "facebook" else "")
        if grant != "authorization_code" or record is None:
            return None, Response.json({"error": "invalid_grant"}, 400)
        if record["provider"] != provider or record["used"]:
            return None, Response.json({"error": "invalid_grant", "reason": "replayed"}, 400)
        if params.get("redirect_uri") not in (None, record["redirect_uri"]):
            return None, Response.json({"error": "invalid_grant", "reason": "redirect_uri"}, 400)
        if record["challenge"]:
            verifier = params.get("code_verifier", "")
            expected = (
                _b64(hashlib.sha256(verifier.encode()).digest())
                if record["method"] == "S256"
                else verifier
            )
            if not verifier or not hmac.compare_digest(expected, record["challenge"]):
                return None, Response.json(
                    {"error": "invalid_grant", "reason": "code_verifier"}, 400
                )
        elif provider == "x":
            return None, Response.json({"error": "invalid_request", "reason": "pkce"}, 400)
        with self._lock:
            record["used"] = True
        return record, None

    def _store_access(self, record: dict[str, Any]) -> str:
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._access[token] = record["identity"]
        return token

    def _identity_for_bearer(self, request: Request) -> dict[str, Any] | None:
        token = request.bearer or request.params.get("access_token")
        with self._lock:
            return self._access.get(token or "")

    # ------------------------------------------------------------------ Google

    def _route_google(self, request: Request, extra: dict[str, Any]) -> Response:
        path = request.path
        if path == "/.well-known/openid-configuration":
            return Response.json(
                {
                    "issuer": "https://accounts.google.com",
                    "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
                    "token_endpoint": "https://oauth2.googleapis.com/token",
                    "userinfo_endpoint": "https://openidconnect.googleapis.com/v1/userinfo",
                    "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
                    "response_types_supported": ["code", "id_token", "code id_token"],
                    "subject_types_supported": ["public"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                    "scopes_supported": ["openid", "email", "profile"],
                    "token_endpoint_auth_methods_supported": [
                        "client_secret_post",
                        "client_secret_basic",
                    ],
                    "claims_supported": [
                        "aud",
                        "email",
                        "email_verified",
                        "exp",
                        "iat",
                        "iss",
                        "sub",
                    ],
                    "code_challenge_methods_supported": ["plain", "S256"],
                }
            )
        if path == "/oauth2/v3/certs":
            return Response.json(self._jwks())
        if path == "/o/oauth2/v2/auth":
            code, record, failure = self._issue_code("google", request, extra)
            if failure or code is None or record is None:
                return failure or Response.json({"error": "no_code"}, 500)
            return self._callback(record, code, request.params.get("response_mode"))
        if path == "/token":
            record, failure = self._redeem("google", request, extra)
            if failure or record is None:
                return failure or Response.json({"error": "invalid_grant"}, 400)
            access = self._store_access(record)
            identity = record["identity"]
            claims: dict[str, Any] = {
                "sub": identity["sub"],
                "email": identity.get("email"),
                "name": identity.get("name", "Ada Lovelace"),
            }
            if "email_verified" in identity:
                claims["email_verified"] = identity["email_verified"]
            id_token = self._id_token(
                issuer="https://accounts.google.com",
                audience=record["client_id"],
                claims={k: v for k, v in claims.items() if v is not None},
                nonce=record["nonce"],
                faults=identity.get("faults", []),
                access_token=access,
                forged=identity.get("forged"),
            )
            return Response.json(
                {
                    "access_token": access,
                    "expires_in": 3599,
                    "scope": "openid email profile",
                    "token_type": "Bearer",
                    "id_token": id_token,
                }
            )
        if path in ("/v1/userinfo", "/oauth2/v3/userinfo", "/userinfo/v2/me"):
            identity = self._identity_for_bearer(request)
            if identity is None:
                return Response.json({"error": "invalid_token"}, 401)
            body: dict[str, Any] = {
                "sub": identity["sub"],
                "id": identity["sub"],
                "email": identity.get("email"),
                "name": identity.get("name"),
            }
            if "email_verified" in identity:
                body["email_verified"] = identity["email_verified"]
                body["verified_email"] = identity["email_verified"]
            return Response.json(body)
        return Response.json({"error": "not_found"}, 404)

    # ------------------------------------------------------------------ Apple

    def _route_apple(self, request: Request, extra: dict[str, Any]) -> Response:
        path = request.path
        if path == "/.well-known/openid-configuration":
            return Response.json(
                {
                    "issuer": "https://appleid.apple.com",
                    "authorization_endpoint": "https://appleid.apple.com/auth/authorize",
                    "token_endpoint": "https://appleid.apple.com/auth/token",
                    "jwks_uri": "https://appleid.apple.com/auth/keys",
                    "response_types_supported": ["code"],
                    "response_modes_supported": ["query", "fragment", "form_post"],
                    "subject_types_supported": ["pairwise"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                    "scopes_supported": ["openid", "email", "name"],
                    "token_endpoint_auth_methods_supported": ["client_secret_post"],
                    "claims_supported": [
                        "aud",
                        "email",
                        "email_verified",
                        "exp",
                        "iat",
                        "iss",
                        "is_private_email",
                        "real_user_status",
                        "sub",
                    ],
                }
            )
        if path == "/auth/keys":
            return Response.json(self._jwks())
        if path == "/auth/authorize":
            mode = request.params.get("response_mode")
            scope = request.params.get("scope", "")
            if ("name" in scope or "email" in scope) and mode != "form_post":
                # Apple refuses name/email scopes unless the response comes back by POST.
                return Response.json(
                    {
                        "error": "invalid_request",
                        "error_description": (
                            "response_mode must be form_post when scope includes name or email"
                        ),
                    },
                    400,
                )
            code, record, failure = self._issue_code("apple", request, extra)
            if failure or code is None or record is None:
                return failure or Response.json({"error": "no_code"}, 500)
            front_channel: dict[str, str] = {}
            if "id_token" in request.params.get("response_type", "").split():
                # The hybrid flow (`response_type=code id_token`) delivers the ID token through
                # the browser, with no client secret and no back-channel exchange.
                identity = record["identity"]
                hybrid_claims: dict[str, Any] = {
                    "sub": identity["sub"],
                    "email": identity.get("email"),
                    "is_private_email": "false",
                    "auth_time": int(time.time()),
                }
                if "email_verified" in identity:
                    hybrid_claims["email_verified"] = identity["email_verified"]
                front_channel["id_token"] = self._id_token(
                    issuer="https://appleid.apple.com",
                    audience=record["client_id"],
                    claims={k: v for k, v in hybrid_claims.items() if v is not None},
                    nonce=record["nonce"],
                    faults=identity.get("faults", []),
                    access_token=None,
                    forged=identity.get("forged"),
                )
            return self._callback(record, code, mode, front_channel)
        if path == "/auth/token":
            # Apple's client secret arrives under `secret`, not `client_secret`: GoTrue sets it
            # itself (`internal/api/provider/apple.go`, `oauth2.SetAuthURLParam("secret", ...)`,
            # which is the parameter Apple's own web flow documents). x/oauth2 may add
            # `client_secret` as well, depending on the auth style it detected for this endpoint,
            # and may retry with the other style. Reading only one of the two made this endpoint
            # depend on that retry: the bake-off's Apple check passed on the *second* attempt, and a
            # run whose first attempt was not retried failed. Either name is the secret; which one
            # arrived is recorded.
            field = "client_secret" if "client_secret" in request.form else "secret"
            secret = request.form.get(field, "")
            extra["client_secret_field"] = field if secret else None
            extra["client_secret_is_jwt"] = secret.count(".") == 2
            try:
                secret_claims = jwt.decode(
                    secret,
                    self._apple_public,
                    algorithms=["ES256"],
                    audience="https://appleid.apple.com",
                    options={"require": ["iss", "sub", "aud", "exp", "iat"]},
                )
            except jwt.InvalidTokenError as error:
                extra["client_secret_error"] = type(error).__name__
                return Response.json({"error": "invalid_client"}, 400)
            if secret_claims["iss"] != APPLE_TEAM_ID:
                return Response.json({"error": "invalid_client", "reason": "team"}, 400)
            record, failure = self._redeem("apple", request, extra)
            if failure or record is None:
                return failure or Response.json({"error": "invalid_grant"}, 400)
            if secret_claims["sub"] != record["client_id"]:
                return Response.json({"error": "invalid_client", "reason": "sub"}, 400)
            access = self._store_access(record)
            identity = record["identity"]
            claims = {
                "sub": identity["sub"],
                "email": identity.get("email"),
                "is_private_email": "false",
                "real_user_status": 2,
                "nonce_supported": True,
                "auth_time": int(time.time()),
            }
            if "email_verified" in identity:
                claims["email_verified"] = identity["email_verified"]
            id_token = self._id_token(
                issuer="https://appleid.apple.com",
                audience=record["client_id"],
                claims={k: v for k, v in claims.items() if v is not None},
                nonce=record["nonce"],
                faults=identity.get("faults", []),
                access_token=access,
                forged=identity.get("forged"),
            )
            return Response.json(
                {
                    "access_token": access,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": secrets.token_urlsafe(16),
                    "id_token": id_token,
                }
            )
        return Response.json({"error": "not_found"}, 404)

    # ------------------------------------------------------------------ Facebook

    def _route_facebook(self, request: Request, extra: dict[str, Any]) -> Response:
        path = request.path
        extra["graph_version"] = path.split("/")[1] if path.startswith("/v") else None
        stripped = path
        if path.startswith("/v") and "/" in path[1:]:
            stripped = "/" + path.split("/", 2)[2]
        if stripped in ("/dialog/oauth", "/oauth/authorize"):
            code, record, failure = self._issue_code("facebook", request, extra)
            if failure or code is None or record is None:
                return failure or Response.json({"error": "no_code"}, 500)
            return self._callback(record, code, None)
        if stripped == "/oauth/access_token":
            record, failure = self._redeem("facebook", request, extra)
            if failure or record is None:
                return failure or Response.json({"error": {"message": "invalid code"}}, 400)
            access = self._store_access(record)
            return Response.json(
                {"access_token": access, "token_type": "bearer", "expires_in": 5183944}
            )
        if stripped == "/me":
            identity = self._identity_for_bearer(request)
            if identity is None:
                return Response.json({"error": {"message": "Invalid OAuth access token."}}, 400)
            proof = request.query.get("appsecret_proof")
            extra["appsecret_proof"] = proof is not None
            if proof is not None:
                token = request.bearer or request.params.get("access_token", "")
                expected = hmac.new(
                    SECRETS["facebook"].encode(), token.encode(), hashlib.sha256
                ).hexdigest()
                if not hmac.compare_digest(expected, proof):
                    return Response.json({"error": {"message": "Invalid appsecret_proof"}}, 400)
            body: dict[str, Any] = {
                "id": identity["sub"],
                "name": identity.get("name", "Ada Lovelace"),
                "first_name": "Ada",
                "last_name": "Lovelace",
                "picture": {"data": {"url": "https://example.test/p.png"}},
            }
            if identity.get("email"):
                body["email"] = identity["email"]
            return Response.json(body)
        return Response.json({"error": "not_found"}, 404)

    # ------------------------------------------------------------------ Microsoft

    def _route_microsoft(self, request: Request, extra: dict[str, Any]) -> Response:
        if request.host == "graph.microsoft.com":
            identity = self._identity_for_bearer(request)
            if identity is None:
                return Response.json({"error": {"code": "InvalidAuthenticationToken"}}, 401)
            body: dict[str, Any] = {
                "id": identity["sub"],
                "displayName": identity.get("name", "Ada Lovelace"),
                "givenName": "Ada",
                "surname": "Lovelace",
                "userPrincipalName": identity.get("upn", identity.get("email", "")),
            }
            if identity.get("email"):
                body["mail"] = identity["email"]
            return Response.json(body)
        parts = request.path.strip("/").split("/")
        tenant = parts[0] if parts else "common"
        rest = "/" + "/".join(parts[1:])
        tid = (
            MICROSOFT_CONSUMER_TENANT
            if tenant in ("common", "organizations", "consumers")
            else tenant
        )
        issuer = f"https://login.microsoftonline.com/{tid}/v2.0"
        if rest == "/v2.0/.well-known/openid-configuration":
            return Response.json(
                {
                    "issuer": issuer,
                    "authorization_endpoint": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
                    "token_endpoint": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
                    "jwks_uri": f"https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys",
                    "userinfo_endpoint": "https://graph.microsoft.com/oidc/userinfo",
                    "response_types_supported": ["code", "id_token", "code id_token"],
                    "subject_types_supported": ["pairwise"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                    "scopes_supported": ["openid", "profile", "email", "offline_access"],
                    "token_endpoint_auth_methods_supported": [
                        "client_secret_post",
                        "client_secret_basic",
                    ],
                    "claims_supported": ["sub", "iss", "aud", "exp", "iat", "name", "email", "tid"],
                }
            )
        if rest == "/discovery/v2.0/keys":
            return Response.json(self._jwks())
        if rest == "/oauth2/v2.0/authorize":
            code, record, failure = self._issue_code("microsoft", request, extra)
            if failure or code is None or record is None:
                return failure or Response.json({"error": "no_code"}, 500)
            return self._callback(record, code, request.params.get("response_mode"))
        if rest == "/oauth2/v2.0/token":
            record, failure = self._redeem("microsoft", request, extra)
            if failure or record is None:
                return failure or Response.json({"error": "invalid_grant"}, 400)
            access = self._store_access(record)
            identity = record["identity"]
            claims = {
                "sub": identity["sub"],
                "oid": identity["sub"],
                "tid": tid,
                "ver": "2.0",
                "name": identity.get("name", "Ada Lovelace"),
                "preferred_username": identity.get("upn", identity.get("email", "")),
            }
            if identity.get("email") and identity.get("email_claim", True):
                claims["email"] = identity["email"]
            if "xms_edov" in identity:
                # The optional claim Microsoft documents for "the email's domain owner is
                # verified"; absent unless the application configured it.
                claims["xms_edov"] = identity["xms_edov"]
            id_token = self._id_token(
                issuer=issuer,
                audience=record["client_id"],
                claims=claims,
                nonce=record["nonce"],
                faults=identity.get("faults", []),
                access_token=access,
                forged=identity.get("forged"),
            )
            return Response.json(
                {
                    "token_type": "Bearer",
                    "scope": "openid profile email User.Read",
                    "expires_in": 3599,
                    "access_token": access,
                    "id_token": id_token,
                    "refresh_token": secrets.token_urlsafe(16),
                }
            )
        return Response.json({"error": "not_found"}, 404)

    # ------------------------------------------------------------------ X

    def _route_x(self, request: Request, extra: dict[str, Any]) -> Response:
        path = request.path
        if path == "/i/oauth2/authorize":
            code, record, failure = self._issue_code("x", request, extra, require_pkce=True)
            if failure or code is None or record is None:
                return failure or Response.json({"error": "no_code"}, 500)
            return self._callback(record, code, None)
        if path == "/2/oauth2/token":
            record, failure = self._redeem("x", request, extra)
            if failure or record is None:
                return failure or Response.json({"error": "invalid_request"}, 400)
            access = self._store_access(record)
            return Response.json(
                {
                    "token_type": "bearer",
                    "expires_in": 7200,
                    "access_token": access,
                    "scope": "users.email tweet.read users.read offline.access",
                    "refresh_token": secrets.token_urlsafe(16),
                }
            )
        if path == "/2/users/me":
            identity = self._identity_for_bearer(request)
            if identity is None:
                return Response.json({"title": "Unauthorized", "status": 401}, 401)
            data: dict[str, Any] = {
                "id": identity["sub"],
                "name": identity.get("name", "Ada Lovelace"),
                "username": identity.get("username", "ada"),
            }
            if identity.get("email"):
                data["confirmed_email"] = identity["email"]
            return Response.json({"data": data})
        # ---- OAuth 1.0a (the legacy handshake some candidates still implement)
        if path == "/oauth/request_token":
            auth = request.headers.get("authorization", "")
            callback = ""
            for part in auth.removeprefix("OAuth ").split(","):
                key, _, value = part.strip().partition("=")
                if key == "oauth_callback":
                    callback = parse_qs("v=" + value.strip('"'))["v"][0]
            # twitter4j sends the callback in the form body, others in the Authorization header.
            callback = callback or request.params.get("oauth_callback", "")
            token = secrets.token_urlsafe(12)
            with self._lock:
                self._oauth1_requests[token] = {"callback": callback}
            body = urlencode(
                {
                    "oauth_token": token,
                    "oauth_token_secret": secrets.token_urlsafe(12),
                    "oauth_callback_confirmed": "true",
                }
            )
            return Response(200, body, "application/x-www-form-urlencoded")
        if path in ("/oauth/authenticate", "/oauth/authorize"):
            token = request.query.get("oauth_token", "")
            identity = self._next_identity("x")
            with self._lock:
                pending = self._oauth1_requests.get(token)
            if pending is None or identity is None:
                return Response.json({"error": "invalid_request_token"}, 400)
            verifier = secrets.token_urlsafe(12)
            pending.update({"verifier": verifier, "identity": identity})
            callback = pending["callback"]
            separator = "&" if "?" in callback else "?"
            return Response.redirect(
                f"{callback}{separator}"
                + urlencode({"oauth_token": token, "oauth_verifier": verifier})
            )
        if path == "/oauth/access_token":
            auth = request.headers.get("authorization", "")
            fields = {}
            for part in auth.removeprefix("OAuth ").split(","):
                key, _, value = part.strip().partition("=")
                fields[key] = parse_qs("v=" + value.strip('"'))["v"][0] if value else ""
            token = fields.get("oauth_token") or request.params.get("oauth_token", "")
            verifier = fields.get("oauth_verifier") or request.params.get("oauth_verifier", "")
            with self._lock:
                pending = self._oauth1_requests.get(token)
            if pending is None or pending.get("verifier") != verifier:
                return Response.json({"error": "invalid_verifier"}, 401)
            access = secrets.token_urlsafe(12)
            with self._lock:
                self._access[access] = pending["identity"]
            identity = pending["identity"]
            body = urlencode(
                {
                    "oauth_token": access,
                    "oauth_token_secret": secrets.token_urlsafe(12),
                    "user_id": identity["sub"],
                    "screen_name": identity.get("username", "ada"),
                }
            )
            return Response(200, body, "application/x-www-form-urlencoded")
        if path in ("/1.1/account/verify_credentials.json", "/1.1/account/verify_credentials"):
            auth = request.headers.get("authorization", "")
            token = ""
            for part in auth.removeprefix("OAuth ").split(","):
                key, _, value = part.strip().partition("=")
                if key == "oauth_token":
                    token = parse_qs("v=" + value.strip('"'))["v"][0]
            with self._lock:
                identity = self._access.get(token)
            if identity is None:
                return Response.json({"errors": [{"code": 89}]}, 401)
            extra["include_email"] = request.query.get("include_email")
            body_json: dict[str, Any] = {
                "id": int(identity["sub"]) if str(identity["sub"]).isdigit() else 0,
                "id_str": identity["sub"],
                "name": identity.get("name", "Ada Lovelace"),
                "screen_name": identity.get("username", "ada"),
            }
            if identity.get("email") and request.query.get("include_email") == "true":
                body_json["email"] = identity["email"]
            return Response.json(body_json)
        return Response.json({"error": "not_found"}, 404)

    # ------------------------------------------------------------------ Turnstile

    def _route_turnstile(self, request: Request, extra: dict[str, Any]) -> Response:
        if request.path != "/turnstile/v0/siteverify":
            return Response.json({"error": "not_found"}, 404)
        token = request.params.get("response", "")
        extra["turnstile_token"] = token[:6]
        ok = token.startswith("ok-")
        body: dict[str, Any] = {
            "success": ok,
            "error-codes": [] if ok else ["invalid-input-response"],
        }
        return Response.json(body)


def _handler_for(mock: Mock, control: bool) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _dispatch(self, method: str) -> None:
            raw = self._body()
            parts = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
            headers = {k.lower(): v for k, v in self.headers.items()}
            if control:
                response = self._control(method, parts.path, query, raw)
            else:
                form: dict[str, str] = {}
                if "application/x-www-form-urlencoded" in headers.get("content-type", ""):
                    parsed = parse_qs(raw.decode(), keep_blank_values=True)
                    form = {k: v[0] for k, v in parsed.items()}
                host = headers.get("host", "").split(":")[0].lower()
                response = mock.handle(Request(host, method, parts.path, query, form, headers))
            self.send_response(response.status)
            for key, value in response.headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            self.wfile.write(response.body)

        def _control(self, method: str, path: str, query: dict[str, str], raw: bytes) -> Response:
            if path == "/_ctl/health":
                return Response.json({"ok": True})
            if path == "/_ctl/identity" and method == "POST":
                mock.queue_identity(json.loads(raw))
                return Response.json({"queued": True})
            if path == "/_ctl/reset" and method == "POST":
                mock.reset()
                return Response.json({"reset": True})
            if path == "/_ctl/log":
                return Response.json(mock.log_since(int(query.get("since", "0"))))
            return Response.json({"error": "not_found"}, 404)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

    return Handler


def serve(certificate_directory: Path, tls_port: int, control_port: int) -> None:
    """Run the TLS provider port and the plain control port until the process is stopped."""
    mock = Mock(certificate_directory)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        certificate_directory / "server.pem", certificate_directory / "server.key"
    )
    tls_server = ThreadingHTTPServer(("0.0.0.0", tls_port), _handler_for(mock, False))
    tls_server.socket = context.wrap_socket(tls_server.socket, server_side=True)
    control_server = ThreadingHTTPServer(("0.0.0.0", control_port), _handler_for(mock, True))
    tls_server.daemon_threads = True
    control_server.daemon_threads = True
    threading.Thread(target=control_server.serve_forever, daemon=True).start()
    logger.info("mock providers on %d (TLS), control on %d", tls_port, control_port)
    tls_server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--certs", type=Path, required=True)
    parser.add_argument("--tls-port", type=int, default=443)
    parser.add_argument("--control-port", type=int, default=8080)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    serve(args.certs, args.tls_port, args.control_port)


if __name__ == "__main__":
    main()
