"""The `IdentityProvider` interface, and its OIDC implementation (§5.2, §32.4).

**Authentication sits behind an interface that takes a bearer token and returns
`(provider, subject, email, email_verified, issued_at)`, verifying the token's signature,
expiry, audience and issuer against a JWKS endpoint.** That is a standard OIDC mechanism, not
a vendor mechanism, and it is the reason Supabase Auth is a launch choice rather than a
lock-in: migrating to a different OIDC provider — or to a self-hosted one — is one
implementation of this protocol plus a `user_identities` backfill (§32.67).

**This backend never stores a password hash, never implements an OAuth callback, and
never mints its own long-lived session credential.** A credential store is a security
surface that must be defended forever, and §32.4 declines to open one.

**Nothing outside this package knows an identity provider exists.** Every other package
receives a resolved `user_id`. The `provider` string this module returns is data in
`user_identities` and goes nowhere else.

**The residual cost, stated rather than hidden** (§32.4): migrating providers still
requires either a password-hash export or a reset flow for credentialed accounts. The
interface removes the schema-wide cost of a migration, not that one.

Every failure here raises `IdentityVerificationError`, which the authorization dependency
turns into one `401` with one message. That uniformity is deliberate: a caller must not
be able to distinguish "expired" from "wrong audience" from "unknown key", because the
difference is only useful to someone probing the boundary (§21.2, §26.3).
"""

from __future__ import annotations

import logging
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable

import httpx2
import jwt

from eulen.accounts.models import Language
from eulen.accounts.reference import MAX_NAME_LENGTH

logger = logging.getLogger(__name__)

LAUNCH_PROVIDER: Final = "supabase"
"""The `provider` value the launch implementation records in `user_identities` (§5.2).

A stable short name rather than the issuer URL. An issuer URL changes when a project is
moved or a domain is re-pointed, and every `user_identities` row keyed on it would then
be orphaned — which is exactly the re-keying §32.67 exists to avoid, arriving through
the one table that was supposed to absorb it.
"""

SIGNING_ALGORITHMS: Final[tuple[str, ...]] = ("RS256", "ES256")
"""Signature algorithms accepted from the JWKS endpoint.

Asymmetric only, and enumerated rather than read from the token. Accepting the token's
own `alg` is the classic JWT confusion attack: a token claiming `HS256` would be
verified with the public key as an HMAC secret, and the public key is public. `none` is
excluded by the same enumeration.
"""

JWKS_FETCH_TIMEOUT_SECONDS: Final = 5.0
"""How long a JWKS fetch may take. On the request path for the first request after a
cache expiry, so short."""

MIN_JWKS_REFETCH_SECONDS: Final = 30.0
"""Floor between two refetches triggered by an unknown key id, and between two tries at a
refresh the provider does not answer.

Key rotation must be picked up without waiting out the cache, so the *first* unknown
`kid` after any ordinary fetch always refetches. But an unknown `kid` is also exactly
what a flood of forged tokens looks like, so the floor applies between one forced
refetch and the next — turning the rotation path from an outbound amplifier into at
most two requests a minute.

Measured against the previous *forced* fetch rather than against the cache's age, which
is the distinction that makes rotation work at all: a key published a second after the
last ordinary fetch would otherwise be unreachable for the whole floor.

A refresh is held to the same floor because the cached set is still good: tried again on every
request, a provider that is down would make each one wait `JWKS_FETCH_TIMEOUT_SECONDS`. A
refetch the provider did not answer is tried again after only that long, because until one
succeeds everybody whose token a new key signed is refused.
"""


SIGN_UP_LOCALE_KEY: Final = "locale"
"""The key the client puts the interface language under at sign-up, `options.data.locale`, which
the identity provider stores as `user_metadata.locale` (`AuthEmail.md` §6).

For an account that signed up through an OAuth provider the same key may hold that provider's
`locale` claim instead: GoTrue merges the provider's claims into `user_metadata` when it links the
identity (`internal/api/external.go:326`, `provider/provider.go:107`). That is the language of the
student's Google or Facebook account, not the one they chose on Eulen's screens, so it is not read
as theirs (`signed_up_with_email`): such an account takes the language its first request was sent in
(`dependencies._provision`).

GoTrue puts `user_metadata` into every access token it issues (`internal/tokens/service.go:84`,
`:724`; the custom access token hook in `sql/0002_email_verified_hook.sql` only adds
`email_verified`), so the value reaches the backend twice: in the send-email hook's payload, and in
the first authenticated request, where `create_account` saves it as the account's
`preferred_language` (§32.115)."""


EMAIL_SIGN_UP: Final = "email"
"""`app_metadata.provider` for an account made with an email and password. GoTrue writes
`app_metadata` itself and no client can, and `provider` names how the account was first made."""


def signed_up_with_email(app_metadata: Mapping[str, object] | None) -> bool:
    """Whether `user_metadata.locale` is Eulen's own client's value rather than an OAuth
    provider's claim.

    A token that names no provider is taken as the client's own: an identity provider that does
    not publish the claim merges nobody else's `locale` in either.
    """
    return app_metadata is None or app_metadata.get("provider", EMAIL_SIGN_UP) == EMAIL_SIGN_UP


def sign_up_language(user_metadata: Mapping[str, object] | None) -> Language | None:
    """The interface language the client sent at sign-up, or `None`.

    Exactly `"ar"` or `"en"`, and nothing else: the value is whatever a caller wrote into its own
    sign-up request, so anything that is not one of Eulen's two languages is ignored rather than
    guessed at (`AuthEmail.md` §6).
    """
    if user_metadata is None:
        return None
    value = user_metadata.get(SIGN_UP_LOCALE_KEY)
    for language in Language:
        if value == language.value:
            return language
    return None


PICTURE_KEYS: Final[tuple[str, ...]] = ("avatar_url", "picture")
"""Where the identity provider names the account's picture in `user_metadata`, in order.

GoTrue sets both from what the OAuth provider returns — Google's `picture`, Facebook's
`picture.data.url`, X's `profile_image_url_https` (`internal/api/provider/google.go`,
`facebook.go`, `twitter.go` at v2.197.0) — and merges them into `user_metadata` when it links the
identity, which every access token carries (see `SIGN_UP_LOCALE_KEY`). Apple and Microsoft supply
none. `avatar_url` first, because it is the one every provider sets; `picture` is the newer name for
the same value."""

NAME_KEYS: Final[tuple[str, ...]] = ("full_name", "name")
"""Where the identity provider names the person in `user_metadata`, in order: GoTrue's
`full_name` and `name`, both set from the OAuth provider's own name for the account."""

MAX_PICTURE_ADDRESS_LENGTH: Final = 2048
"""The longest picture address taken from a token. Longer than any provider's (Google's carry a
size suffix, Facebook's a signature), and short enough that nothing unbounded is kept."""


def provider_picture(user_metadata: Mapping[str, object] | None) -> str | None:
    """The address of the account's picture at its identity provider, or `None`.

    Only an absolute `https` address is taken; anything else is not a picture this backend will
    fetch, and is ignored rather than guessed at. Whether the host may be fetched from at all is
    decided where it is fetched (`agent.pictures`), against `provider_picture_hosts`.
    """
    if user_metadata is None:
        return None
    for key in PICTURE_KEYS:
        value = user_metadata.get(key)
        if (
            isinstance(value, str)
            and value.startswith("https://")
            and len(value) <= MAX_PICTURE_ADDRESS_LENGTH
        ):
            return value
    return None


def provider_name(user_metadata: Mapping[str, object] | None) -> str | None:
    """The person's name as their identity provider gives it, trimmed, or `None`.

    Bounded like a name the student types (`MAX_NAME_LENGTH`): a longer one is not a name and is
    ignored, and so is one that holds a control character or nothing to see. The joiners and
    direction marks an Arabic or Persian name may be written with are invisible and are part of
    it."""
    if user_metadata is None:
        return None
    for key in NAME_KEYS:
        value = user_metadata.get(key)
        if not isinstance(value, str):
            continue
        name = " ".join(value.split())
        seen = "".join(each for each in name if unicodedata.category(each) != "Cf")
        if seen and seen.isprintable() and len(name) <= MAX_NAME_LENGTH:
            return name
    return None


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    """What §5.2's interface returns: the six facts, the two §16.6 adds, and nothing else.

    Deliberately not the decoded token. A claim set is a provider-shaped object, and
    letting one past this boundary is how a provider's schema reaches the domain model —
    the coupling §32.4 exists to prevent, arriving as a convenience.
    """

    provider: str
    subject: str
    email: str
    email_verified: bool
    issued_at: datetime
    """When the provider issued the token. It goes on naming the address as it was then, so this is
    what tells an older address from a newer one (`dependencies._reconcile`)."""

    signed_up_in: Language | None = None
    """The interface language the student signed up in with an email (`sign_up_language`), or
    `None` — always `None` for an OAuth sign-up, whose token carries only its provider's locale.
    Read only when the account is created, to seed its saved preference."""

    picture_url: str | None = None
    """The address of the account's picture at its identity provider (`provider_picture`), or
    `None`. Fetched, re-encoded and stored the first time each address is seen (§16.6); never
    handed to a client, which is shown only pictures this backend serves."""

    name: str | None = None
    """The person's name as their identity provider gives it (`provider_name`), or `None`. Read
    only when the account is created, to seed its display name (§16.6)."""


@runtime_checkable
class IdentityProvider(Protocol):
    """§5.2's interface. Bearer token in, its facts out."""

    async def verify(self, token: str) -> VerifiedIdentity:
        """Verify `token` and return the identity it asserts.

        Raises `IdentityVerificationError` for every rejection, whatever the cause.
        """
        ...


class IdentityVerificationError(Exception):
    """A bearer token was not accepted.

    Carries a `reason` for the server-side log and never for the response. The reason is
    a short code rather than the underlying exception's text, because a JWT library's
    message can quote parts of the token it rejected (§21.1's scrubbing covers the log
    either way, but not putting it there is cheaper than redacting it).
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"The bearer token was not accepted: {reason}.")


class IdentityProviderNotConfiguredError(RuntimeError):
    """No issuer, JWKS endpoint or audience is configured.

    Reachable only in `local` and `test`, where every dependency is optional so a fresh
    checkout runs (§30.3). A deployment without an identity provider is a deployment
    nobody can sign in to, which is a configuration failure rather than a runtime state
    to degrade into — so it raises rather than rejecting every token as unauthenticated,
    which would look identical to a client sending a bad one.
    """

    def __init__(self) -> None:
        super().__init__(
            "IDENTITY_ISSUER, IDENTITY_JWKS_URL and IDENTITY_AUDIENCE are not all set, "
            "so no bearer token can be verified."
        )


class OidcIdentityProvider:
    """§5.2's interface, implemented against any OIDC provider's JWKS endpoint.

    Supabase Auth is the launch implementation — meaning this class pointed at Supabase's
    issuer, audience and JWKS URL, not a Supabase-specific code path. There is no
    Supabase SDK anywhere in this backend (§32.3, §32.67), and moving to a different OIDC
    provider is three configuration values.
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        provider: str,
        issuer: str | None,
        jwks_url: str | None,
        audience: str | None,
        cache_seconds: int,
    ) -> None:
        self._client = client
        self._provider = provider
        self._issuer = issuer
        self._jwks_url = jwks_url
        self._audience = audience
        self._cache_seconds = cache_seconds
        self._keys: jwt.PyJWKSet | None = None
        self._refresh_from = 0.0
        self._force_from = 0.0

    @property
    def is_configured(self) -> bool:
        """Whether all three OIDC coordinates are present. No I/O."""
        return None not in (self._issuer, self._jwks_url, self._audience)

    async def _key_set(self, *, force: bool = False) -> jwt.PyJWKSet:
        """The signing keys, fetched at most once per cache window.

        `force` is the rotation path: a token whose `kid` is absent from the cached set
        is either forged or signed with a key published since the last fetch, and only a
        refetch can tell those apart.
        """
        if self._jwks_url is None:
            raise IdentityProviderNotConfiguredError

        now = time.monotonic()
        if self._keys is not None:
            if now < (self._force_from if force else self._refresh_from):
                return self._keys
            if not force:
                # Moved before the fetch, so one request waits for a slow or absent provider
                # while the others go on with the cached set.
                self._refresh_from = now + MIN_JWKS_REFETCH_SECONDS

        try:
            response = await self._client.get(self._jwks_url, timeout=JWKS_FETCH_TIMEOUT_SECONDS)
            response.raise_for_status()
            key_set = jwt.PyJWKSet.from_dict(response.json())
        except Exception as error:
            if force:
                self._force_from = time.monotonic() + JWKS_FETCH_TIMEOUT_SECONDS
            if self._keys is not None:
                # A provider blip must not sign every student out. The cached set is
                # still cryptographically valid — key material does not expire when a
                # fetch fails — so it is used until the provider answers again.
                logger.warning("JWKS refresh failed; using the cached key set", exc_info=True)
                return self._keys
            raise IdentityVerificationError("jwks_unavailable") from error

        if force:
            # Moved after the fetch, so requests that meet a new key together all find it.
            self._force_from = now + MIN_JWKS_REFETCH_SECONDS
        self._keys = key_set
        self._refresh_from = now + self._cache_seconds
        return key_set

    def _signing_key(self, key_set: jwt.PyJWKSet, kid: str | None) -> jwt.PyJWK:
        for key in key_set.keys:
            if key.key_id == kid:
                return key
        raise KeyError(kid)

    async def verify(self, token: str) -> VerifiedIdentity:
        """Verify signature, expiry, audience and issuer, then return its facts."""
        if not self.is_configured:
            raise IdentityProviderNotConfiguredError

        try:
            header = jwt.get_unverified_header(token)
        except Exception as error:
            raise IdentityVerificationError("malformed_token") from error

        kid = header.get("kid")
        key_set = await self._key_set()
        try:
            key = self._signing_key(key_set, kid)
        except KeyError:
            try:
                key = self._signing_key(await self._key_set(force=True), kid)
            except KeyError as error:
                raise IdentityVerificationError("unknown_key") from error

        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=list(SIGNING_ALGORITHMS),
                audience=self._audience,
                issuer=self._issuer,
                # Every one of these is verified rather than merely decoded. `require`
                # is the half that matters most: a token *missing* `exp` passes an
                # expiry check that has nothing to check, which is how "verified" comes
                # to mean "parsed".
                options={
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_aud": True,
                    "verify_iss": True,
                    "require": ["exp", "iat", "iss", "aud", "sub"],
                },
            )
        except jwt.InvalidTokenError as error:
            raise IdentityVerificationError(type(error).__name__) from error

        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise IdentityVerificationError("missing_subject")

        email = claims.get("email")
        if not isinstance(email, str):
            email = ""

        claimed = claims.get("user_metadata")
        metadata = claimed if isinstance(claimed, Mapping) else None
        stated = claims.get("app_metadata")
        app_metadata = stated if isinstance(stated, Mapping) else None
        return VerifiedIdentity(
            provider=self._provider,
            subject=subject,
            email=email,
            # Absent means unverified. §6.2's gate is a hard entitlement block, and a
            # missing claim resolving to "verified" would open it for every provider
            # that does not publish the claim at all.
            email_verified=claims.get("email_verified") is True,
            issued_at=datetime.fromtimestamp(int(claims["iat"]), UTC),
            signed_up_in=(
                sign_up_language(metadata) if signed_up_with_email(app_metadata) else None
            ),
            picture_url=provider_picture(metadata),
            name=provider_name(metadata),
        )
