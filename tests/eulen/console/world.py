"""Everything outside the console that its tests need, with real cryptography.

Nothing here reaches the network. The console's one HTTP client is given `World` as its
transport, and `World` answers for the three hosts the console calls:

- **Google's token endpoint and key set**, by `Google`: a real RSA key, a JWKS that publishes
  its public half, and ID tokens signed with it. The token endpoint refuses a code it did not
  issue, a wrong client secret or redirect address, and a PKCE verifier that does not match
  the challenge the sign-in was started with, as Google's does.
- **The Eulen API's operator surface**, by `Api`: a FastAPI application whose every route is
  guarded by the real `operator_signature` dependency, the one the API's own routes use. A
  request the console signed wrongly is therefore answered `401` here exactly as it would be
  there.
"""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, Request, Response
from fastapi.testclient import TestClient

from config.console import ConsoleSettings
from eulen.console.forwarding import Operation
from eulen.console.google import JWKS_URL, TOKEN_ENDPOINT
from eulen.console.session import CSRF_HEADER
from eulen.security.signed_requests import operator_signature

PUBLIC_URL = "https://admin.example.com"
API_URL = "http://api.internal:8000"
STAFF = "staff@example.com"
CLIENT_ID = "console-client-id.apps.example.com"
CLIENT_SECRET = "console-google-client-secret-for-the-suite"
SESSION_SECRET = "console-session-secret-for-the-suite-0123456789"
API_SECRET = "console-admin-api-secret-for-the-suite"
ACCOUNT_ID = "6f1c2a9e-4b7d-4c1a-9e55-0d2b8a7c3f10"

SESSION_COOKIE = "__Host-eulen_console_session"
SIGN_IN_COOKIE = "__Host-eulen_console_sign_in"
"""The two cookie names, written out: they are part of the contract the dashboard is built on."""


def console_settings(
    *,
    public_url: str = PUBLIC_URL,
    staff: tuple[str, ...] = (STAFF,),
    session_secret: str = SESSION_SECRET,
    api_secret: str = API_SECRET,
) -> ConsoleSettings:
    """The console's settings for a test, every value stated."""
    return ConsoleSettings(
        console_public_url=public_url,
        console_google_client_id=CLIENT_ID,
        console_google_client_secret=CLIENT_SECRET,
        console_staff_emails=staff,
        console_session_secret=session_secret,
        console_api_url=API_URL,
        admin_api_secret=api_secret,
    )


def signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def published(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    """`key`'s public half as a JWKS entry."""
    jwk: dict[str, Any] = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {**jwk, "kid": kid, "use": "sig", "alg": "RS256"}


class Google:
    """Google's token endpoint and key set, issuing ID tokens signed with a real key."""

    def __init__(self, key: rsa.RSAPrivateKey) -> None:
        self.key = key
        self.kid = "console-suite-key"
        self.published_keys = [published(key, self.kid)]
        self.email = STAFF
        self.claims: dict[str, Any] = {}
        """Claims to set on, or with `None` remove from, the next ID token."""
        self.algorithm = "RS256"
        self.signing_secret: Any = None
        """What to sign the next ID token with, in place of the key."""
        self.token_status = 200
        self.token_answer: bytes | None = None
        """What a good exchange is answered with, in place of the tokens."""
        self.unreachable = False
        self.keys_unavailable = False
        self.keys_answer: bytes | None = None
        """What a fetch of the keys is answered with, in place of the key set."""
        self.key_fetches = 0
        self.exchanges: list[dict[str, str]] = []
        self._pending: dict[str, tuple[str, str, str]] = {}

    def authorize(self, location: str) -> str:
        """Act as the staff member choosing their account: read the authorization request the
        console redirected to, and return the code Google would send the browser back with."""
        query = {name: values[0] for name, values in parse_qs(urlsplit(location).query).items()}
        code = f"code-{len(self._pending) + 1}"
        self._pending[code] = (query["nonce"], query["code_challenge"], query["redirect_uri"])
        return code

    def id_token(self, nonce: str) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "azp": CLIENT_ID,
            "sub": "google-subject-1",
            "email": self.email,
            "email_verified": True,
            "nonce": nonce,
            "iat": now,
            "exp": now + 3600,
        } | self.claims
        claims = {name: value for name, value in claims.items() if value is not None}
        return jwt.encode(
            claims,
            self.key if self.signing_secret is None else self.signing_secret,
            algorithm=self.algorithm,
            headers={"kid": self.kid},
        )

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        if self.unreachable:
            raise httpx2.ConnectError("no route to Google", request=request)
        if str(request.url) == JWKS_URL:
            self.key_fetches += 1
            if self.keys_unavailable:
                return httpx2.Response(503)
            if self.keys_answer is not None:
                return httpx2.Response(200, content=self.keys_answer)
            return httpx2.Response(200, json={"keys": self.published_keys})
        assert str(request.url) == TOKEN_ENDPOINT, request.url
        assert request.method == "POST"
        form = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
        self.exchanges.append(form)
        if self.token_status != httpx2.codes.OK:
            # Google's refusal quotes what it refused, which is why the console never logs it.
            return httpx2.Response(
                self.token_status,
                json={"error": "invalid_grant", "error_description": f"Bad code {form['code']}"},
            )
        nonce, challenge, redirect_uri = self._pending.pop(form.get("code", ""), ("", "", ""))
        digest = sha256(form.get("code_verifier", "").encode()).digest()
        if (
            form.get("grant_type") != "authorization_code"
            or form.get("client_id") != CLIENT_ID
            or form.get("client_secret") != CLIENT_SECRET
            or form.get("redirect_uri") != redirect_uri
            or base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != challenge
        ):
            return httpx2.Response(400, json={"error": "invalid_grant"})
        if self.token_answer is not None:
            return httpx2.Response(200, content=self.token_answer)
        return httpx2.Response(
            200,
            json={"id_token": self.id_token(nonce), "access_token": "google-access-token"},
        )


@dataclass(frozen=True)
class Sent:
    """One request as it left the console: the bytes the signature has to cover."""

    method: str
    target: str
    body: bytes
    headers: httpx2.Headers


@dataclass
class Api:
    """The Eulen API's operator surface: every route behind the real signature check."""

    secret: str = API_SECRET
    status: int = 200
    body: bytes = b'{"ok":true}'
    media_type: str | None = "application/json"
    unreachable: bool = False
    sent: list[Sent] = field(default_factory=list)
    """Every request the console sent here, whether or not its signature was accepted."""
    accepted: list[Sent] = field(default_factory=list)
    """The ones whose signature the API's own dependency accepted."""

    def __post_init__(self) -> None:
        app = FastAPI()
        require = operator_signature(lambda _request: self.secret, surface="console-suite")

        @app.api_route(
            "/{path:path}",
            methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            dependencies=[Depends(require)],
        )
        async def answer(request: Request) -> Response:
            self.accepted.append(self.sent[-1])
            return Response(self.body, self.status, media_type=self.media_type)

        self._transport = httpx2.ASGITransport(app=app)

    async def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(
            Sent(
                method=request.method,
                target=request.url.raw_path.decode("ascii"),
                body=request.content,
                headers=request.headers,
            )
        )
        if self.unreachable:
            raise httpx2.ConnectError("connection refused", request=request)
        return await self._transport.handle_async_request(request)


class World(httpx2.AsyncBaseTransport):
    """The console's whole outside: Google and the Eulen API, and nothing else."""

    def __init__(self, google: Google, api: Api) -> None:
        self.google = google
        self.api = api

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host == urlsplit(API_URL).hostname:
            return await self.api.respond(request)
        return self.google.respond(request)


def address_of(operation: Operation) -> str:
    """The console address of `operation`, acting on one account or institution."""
    return "/api" + operation.path.replace("{id}", ACCOUNT_ID)


def refused(response: httpx2.Response, status: int, code: str) -> None:
    """The console's own refusal, in its one shape."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"console_error"}
    assert set(body["console_error"]) == {"code", "message"}
    assert body["console_error"]["code"] == code
    assert body["console_error"]["message"]


def start_sign_in(client: TestClient) -> tuple[str, str]:
    """`GET /api/auth/login`: where the console sent the browser, and the state it sent."""
    response = client.get("/api/auth/login")
    assert response.status_code == httpx2.codes.SEE_OTHER
    location = response.headers["location"]
    return location, parse_qs(urlsplit(location).query)["state"][0]


def sign_in(client: TestClient, google: Google) -> httpx2.Response:
    """A whole sign-in as a browser makes it. Returns the callback's response."""
    location, state = start_sign_in(client)
    return client.get(
        "/api/auth/callback", params={"code": google.authorize(location), "state": state}
    )


def changing(client: TestClient) -> dict[str, str]:
    """The two headers the dashboard sends with every changing request."""
    session = client.get("/api/session")
    assert session.status_code == httpx2.codes.OK, session.text
    return {"Origin": PUBLIC_URL, CSRF_HEADER: session.json()["csrf_token"]}
