"""Signing a staff member in with Google: OpenID Connect's authorization-code flow.

The console sends the browser to Google with a `state`, a `nonce` and a PKCE challenge, and
gets a single-use code back. It exchanges the code itself, server to server, with the
client's secret and the PKCE verifier, and what comes back is an ID token. The address in it
is believed only once all of this holds:

| Check | What it stops |
|---|---|
| RS256 signature against Google's published keys | A token Google did not issue |
| `iss` is Google | A token from another issuer signed with a key of its own |
| `aud` (and `azp`, where present) is this client | A token Google issued to another application |
| `exp`, with `iat` and `sub` present | A token replayed after its time |
| `nonce` is the one this sign-in was started with | A token from somebody else's sign-in |
| `email_verified` is true | An address its holder never proved is theirs |

`RS256` is the only algorithm accepted and is never read from the token: a token claiming
`HS256` would otherwise be verified with a public key as its secret. Whether the address may
use the console is not decided here; this module answers only whose sign-in it was.

The three addresses are Google's published ones, the same its discovery document names
(`https://accounts.google.com/.well-known/openid-configuration`, read 2026-12-28). They are
written here rather than discovered at run time: one fewer request to fail at sign-in, and a
changed endpoint is a change somebody reviews.

**Every failure is one exception with a short reason for the log**, never the provider's own
text, which can quote the code or the token it refused (§21.1). The staff member is told only
that the sign-in failed.
"""

from __future__ import annotations

import base64
import hmac
import logging
import time
from hashlib import sha256
from typing import Any, Final
from urllib.parse import urlencode

import httpx2
import jwt

from config.console import ConsoleSettings, normalise_address

logger = logging.getLogger(__name__)

AUTHORIZATION_ENDPOINT: Final = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT: Final = "https://oauth2.googleapis.com/token"
JWKS_URL: Final = "https://www.googleapis.com/oauth2/v3/certs"

ISSUERS: Final[frozenset[str]] = frozenset({"https://accounts.google.com", "accounts.google.com"})
"""The two forms Google documents for `iss` in an ID token."""

SIGNING_ALGORITHM: Final = "RS256"
"""The algorithm Google signs ID tokens with, and the only one accepted."""

CALLBACK_PATH: Final = "/api/auth/callback"
"""Where Google returns the browser to, under `CONSOLE_PUBLIC_URL`. The Google client's
authorized redirect URI is exactly the two joined (`OPERATIONS.md` §1)."""

REQUEST_TIMEOUT_SECONDS: Final = 10.0
"""How long the code exchange, or a fetch of the keys, may take. A staff member is waiting on
a redirect, and Google answers both in well under a second, so ten is an outage, not a wait."""

JWKS_CACHE_SECONDS: Final = 3600.0
"""How long Google's keys are reused before they are fetched again. Google serves them as
cacheable for several hours and publishes a new key before signing with it; an hour stays
well inside that, and a key the cached set lacks is fetched for at once."""

JWKS_REFETCH_FLOOR_SECONDS: Final = 30.0
"""The least time between two fetches made because a token named a key the cached set lacks,
so sign-ins that keep naming one cost Google a request each half minute, not one each."""

CLOCK_SKEW_SECONDS: Final = 10.0
"""How far Google's clock may be from this process's. An ID token is verified within a moment
of being issued, so with no tolerance a clock one second behind Google's reads every token as
issued in the future and no one can sign in. The same ten seconds are allowed on its hour of
validity, which changes nothing: the token came straight from Google for a code good once."""


class SignInFailedError(Exception):
    """A sign-in did not produce an address to believe. `reason` is for the log alone."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def code_challenge(verifier: str) -> str:
    """PKCE's S256 challenge for `verifier` (RFC 7636 §4.2)."""
    digest = sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class GoogleSignIn:
    """The console's Google client: where to send a browser, and whose code came back."""

    def __init__(self, client: httpx2.AsyncClient, settings: ConsoleSettings) -> None:
        self._client = client
        self._client_id = settings.console_google_client_id
        self._client_secret = settings.console_google_client_secret
        self._redirect_uri = settings.console_public_url + CALLBACK_PATH
        self._keys: jwt.PyJWKSet | None = None
        self._fresh_until = 0.0
        self._refetch_from = 0.0

    def authorization_url(self, *, state: str, nonce: str, verifier: str) -> str:
        """Google's sign-in page for this client, asking for an identity and its address and
        always offering the choice of account."""
        return f"{AUTHORIZATION_ENDPOINT}?" + urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": self._redirect_uri,
                "response_type": "code",
                "scope": "openid email",
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge(verifier),
                "code_challenge_method": "S256",
                "prompt": "select_account",
            }
        )

    async def verified_address(self, code: str, *, verifier: str, nonce: str) -> str:
        """The verified address of whoever completed this sign-in, as the allowlist compares
        addresses. Raises `SignInFailedError` for every other outcome."""
        claims = await self._claims(await self._exchange(code, verifier))

        # An ID token may name several audiences; the one it was issued *to* is then `azp`.
        if claims.get("azp", self._client_id) != self._client_id:
            raise SignInFailedError("issued_to_another_client")
        returned = claims.get("nonce")
        if not isinstance(returned, str) or not hmac.compare_digest(
            returned.encode("utf-8"), nonce.encode("utf-8")
        ):
            raise SignInFailedError("nonce_mismatch")
        address = claims.get("email")
        # Absent is unverified: only Google saying so in as many words counts.
        if claims.get("email_verified") is not True or not isinstance(address, str) or not address:
            raise SignInFailedError("address_unverified")
        return normalise_address(address)

    async def _exchange(self, code: str, verifier: str) -> str:
        """Exchange a sign-in's code for its ID token at Google's token endpoint."""
        try:
            response = await self._client.post(
                TOKEN_ENDPOINT,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "redirect_uri": self._redirect_uri,
                    "code_verifier": verifier,
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except httpx2.RequestError as error:
            raise SignInFailedError("google_unreachable") from error
        if response.status_code != httpx2.codes.OK:
            raise SignInFailedError("code_refused")
        try:
            token = response.json()["id_token"]
        except (ValueError, KeyError, TypeError) as error:
            raise SignInFailedError("no_id_token") from error
        if not isinstance(token, str):
            raise SignInFailedError("no_id_token")
        return token

    async def _claims(self, token: str) -> dict[str, Any]:
        """An ID token's claims, once its signature, issuer, audience and expiry hold."""
        try:
            key_id = jwt.get_unverified_header(token).get("kid")
        except jwt.InvalidTokenError as error:
            raise SignInFailedError("malformed_token") from error
        key = await self._signing_key(key_id)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=[SIGNING_ALGORITHM],
                audience=self._client_id,
                issuer=ISSUERS,
                leeway=CLOCK_SKEW_SECONDS,
                # `require` is the half that makes the rest mean something: a token with no
                # `exp` passes an expiry check that has nothing to check.
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.InvalidTokenError as error:
            raise SignInFailedError(type(error).__name__) from error
        return claims

    async def _signing_key(self, key_id: object) -> jwt.PyJWK:
        """Google's key named `key_id`: from the cached set, or fetched if the set lacks it."""
        for refetch in (False, True):
            for key in (await self._key_set(refetch=refetch)).keys:
                if key.key_id == key_id:
                    return key
        raise SignInFailedError("unknown_key")

    async def _key_set(self, *, refetch: bool) -> jwt.PyJWKSet:
        """Google's signing keys, fetched at most once per cache window. `refetch` asks again
        inside the window, for a key published since, no more often than the floor."""
        now = time.monotonic()
        if self._keys is not None and now < (self._refetch_from if refetch else self._fresh_until):
            return self._keys
        try:
            response = await self._client.get(JWKS_URL, timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            keys = jwt.PyJWKSet(response.json()["keys"])
        # No answer or a refusal; a body that is not JSON, or JSON that is not a key set; a set
        # with no usable key.
        except (httpx2.HTTPError, ValueError, KeyError, TypeError, jwt.PyJWTError) as error:
            if self._keys is not None:
                # Key material does not expire because a fetch failed, so a blip at Google does
                # not stop every sign-in: the cached set is used until Google answers again.
                logger.warning("Google's keys could not be fetched; using the cached set")
                return self._keys
            raise SignInFailedError("keys_unavailable") from error
        self._keys = keys
        self._fresh_until = now + JWKS_CACHE_SECONDS
        self._refetch_from = now + JWKS_REFETCH_FLOOR_SECONDS
        return keys
