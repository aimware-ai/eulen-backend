"""The console's two cookies, and the check every request but sign-in passes.

**Both cookies are signed tokens and nothing is stored.** The console has no database, so a
session is a JWT the console signed itself (HS256 with `CONSOLE_SESSION_SECRET`, and no other
algorithm accepted) carrying the staff member's address, when it ends and a CSRF token. It
ends twelve hours after sign-in and is never renewed: a stolen cookie is good for what is
left of one working day, and nobody is signed in for a week because they kept a tab open.

**What cannot be revoked one by one is revoked by the allowlist.** A stateless session cannot
be withdrawn on its own, so every request reads the allowlist again: removing an address and
redeploying ends that person's access on their next request, whatever their cookie says.
Changing the secret ends everybody's.

**Each token says what it is for.** The session and the sign-in state are signed with the same
secret, so each names its purpose in `aud` and is verified against it. A sign-in cookie
presented as a session is refused, though its signature is good.

**`__Host-` on both cookies.** The prefix makes a browser refuse the cookie unless it is
`Secure`, has `Path=/` and names no `Domain`, so no other site under the same parent domain
can plant a session, or the state of a sign-in it started, in a staff member's browser. Over
plain `http` on a developer's machine a browser will not store such a cookie, so there the
same two cookies are set without the prefix and without `Secure`. That is decided by
`CONSOLE_PUBLIC_URL`, which only admits `http` for `localhost`, and never by the request.

**A changing request proves twice that the dashboard sent it.** `SameSite=Lax` already keeps
the cookie off another site's `POST`. On top of it, every request that is not a read must
carry `X-CSRF-Token` equal to the token in its session, which only a page that could read
`GET /api/session` knows, and an `Origin` equal to `CONSOLE_PUBLIC_URL`. No cross-origin
request is ever allowed to read an answer: the console has no CORS support at all.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import jwt
from fastapi import Request, Response

from config.console import ConsoleSettings
from eulen.console.errors import csrf_failed, not_allowed, not_signed_in

logger = logging.getLogger(__name__)

SESSION_LIFETIME: Final = timedelta(hours=12)
"""How long after sign-in a session ends. Absolute: using the console does not extend it."""

SIGN_IN_LIFETIME: Final = timedelta(minutes=10)
"""How long a staff member has to finish at Google once a sign-in has started."""

ALGORITHM: Final = "HS256"
"""The one algorithm a cookie is signed and verified with, never read from the token."""

SESSION_AUDIENCE: Final = "eulen-console/session"
SIGN_IN_AUDIENCE: Final = "eulen-console/sign-in"

SESSION_COOKIE: Final = "eulen_console_session"
SIGN_IN_COOKIE: Final = "eulen_console_sign_in"
HOST_PREFIX: Final = "__Host-"
"""What both names begin with wherever the dashboard is served over `https`."""

CSRF_HEADER: Final = "X-CSRF-Token"

SAFE_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD", "OPTIONS"})
"""The methods that change nothing. Every other one must prove where it came from."""


@dataclass(frozen=True, slots=True)
class Session:
    """A signed-in staff member, as their cookie states it."""

    email: str
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class SignIn:
    """What a sign-in in progress has to remember between leaving for Google and returning."""

    state: str
    nonce: str
    verifier: str

    @classmethod
    def new(cls) -> SignIn:
        """A sign-in's three unguessable values. The verifier's 86 characters are inside the
        43 to 128 PKCE allows (RFC 7636 §4.1)."""
        return cls(
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(32),
            verifier=secrets.token_urlsafe(64),
        )


def _same(given: str | None, expected: str) -> bool:
    """Constant-time equality with a value a caller supplied. As bytes, because
    `compare_digest` raises on text that is not ASCII, and a header is whatever was sent."""
    return given is not None and hmac.compare_digest(
        given.encode("utf-8"), expected.encode("utf-8")
    )


class Sessions:
    """Issues and reads the two cookies, and authorizes a request."""

    def __init__(self, settings: ConsoleSettings) -> None:
        self._secret = settings.console_session_secret
        self._staff = settings.staff
        self._origin = settings.console_public_url
        self._secure = settings.served_securely
        prefix = HOST_PREFIX if self._secure else ""
        self.session_cookie = prefix + SESSION_COOKIE
        self.sign_in_cookie = prefix + SIGN_IN_COOKIE

    def _sign(self, audience: str, lifetime: timedelta, claims: dict[str, Any]) -> str:
        now = int(time.time())
        return jwt.encode(
            {**claims, "aud": audience, "iat": now, "exp": now + int(lifetime.total_seconds())},
            self._secret,
            algorithm=ALGORITHM,
        )

    def _read(self, token: str | None, audience: str, *claims: str) -> dict[str, Any] | None:
        """A cookie's claims, or `None` for one that is absent, expired, altered, signed with
        another secret or issued for another purpose."""
        if token is None:
            return None
        try:
            decoded: dict[str, Any] = jwt.decode(
                token,
                self._secret,
                algorithms=[ALGORITHM],
                audience=audience,
                # `iat` is recorded, and required, but not compared with the clock: the console
                # issued it, so "in the future" can only mean this replica's clock is a moment
                # behind the one that signed it, and refusing would undo a good sign-in.
                options={"require": ["exp", "iat", "aud", *claims], "verify_iat": False},
            )
        except jwt.InvalidTokenError:
            return None
        return decoded

    def _set(self, response: Response, name: str, token: str, lifetime: timedelta) -> None:
        response.set_cookie(
            name,
            token,
            max_age=int(lifetime.total_seconds()),
            path="/",
            secure=self._secure,
            httponly=True,
            samesite="lax",
        )

    def _clear(self, response: Response, name: str) -> None:
        # With the attributes it was set with: a browser ignores a `__Host-` cookie, a deletion
        # included, that is not `Secure` with `Path=/`.
        response.delete_cookie(name, path="/", secure=self._secure, httponly=True, samesite="lax")

    def admits(self, address: str) -> bool:
        """Whether `address`, as `normalise_address` writes it, is on the staff allowlist."""
        return address in self._staff

    def begin_sign_in(self, response: Response, sign_in: SignIn) -> None:
        """Keep a sign-in's state, nonce and PKCE verifier in the browser that started it,
        where only the console can read them back."""
        token = self._sign(
            SIGN_IN_AUDIENCE,
            SIGN_IN_LIFETIME,
            {"state": sign_in.state, "nonce": sign_in.nonce, "verifier": sign_in.verifier},
        )
        self._set(response, self.sign_in_cookie, token, SIGN_IN_LIFETIME)

    def sign_in_of(self, request: Request, state: str | None) -> SignIn | None:
        """The sign-in this browser started, if `state` is the one it was started with."""
        claims = self._read(
            request.cookies.get(self.sign_in_cookie), SIGN_IN_AUDIENCE, "state", "nonce", "verifier"
        )
        if claims is None or not _same(state, claims["state"]):
            return None
        return SignIn(state=claims["state"], nonce=claims["nonce"], verifier=claims["verifier"])

    def end_sign_in(self, response: Response) -> None:
        """Forget the sign-in, however it ended: its state is good once."""
        self._clear(response, self.sign_in_cookie)

    def open(self, response: Response, email: str) -> None:
        """Sign `email` in for `SESSION_LIFETIME`."""
        token = self._sign(
            SESSION_AUDIENCE,
            SESSION_LIFETIME,
            {"email": email, "csrf": secrets.token_urlsafe(32)},
        )
        self._set(response, self.session_cookie, token, SESSION_LIFETIME)

    def close(self, response: Response) -> None:
        """Sign out: the browser is told to drop the session."""
        self._clear(response, self.session_cookie)

    def authorize(self, request: Request) -> Session:
        """The staff member a request comes from, or the refusal it gets.

        In order: a session the console signed and that has not ended; an address still on the
        allowlist as it is configured now; and, for anything but a read, the session's own
        CSRF token and the dashboard's origin.
        """
        claims = self._read(
            request.cookies.get(self.session_cookie), SESSION_AUDIENCE, "email", "csrf"
        )
        if claims is None:
            raise not_signed_in()
        session = Session(
            email=claims["email"],
            csrf_token=claims["csrf"],
            expires_at=datetime.fromtimestamp(claims["exp"], UTC),
        )
        if not self.admits(session.email):
            logger.warning(
                "A session was refused: its address is no longer on the allowlist",
                extra={"staff": session.email},
            )
            raise not_allowed()
        if request.method not in SAFE_METHODS and not (
            request.headers.get("origin") == self._origin
            and _same(request.headers.get(CSRF_HEADER), session.csrf_token)
        ):
            logger.warning(
                "A changing request was refused: it did not prove the dashboard sent it",
                extra={"staff": session.email},
            )
            raise csrf_failed()
        return session
