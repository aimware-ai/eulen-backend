"""§5.2's `IdentityProvider`, verified against real keys and a real JWKS document.

The token verification here is genuine: an RSA keypair is generated in the test, tokens
are signed with it, and the JWKS endpoint the provider fetches serves that key's public
half. Only the *network* is a double. That distinction matters — a test that stubbed
`jwt.decode` would assert that this module calls a library, which is not the property
worth holding. The property worth holding is that a token with the wrong issuer, the
wrong audience, an expired `exp`, a missing claim, or a signature from another key is
rejected, and each of those needs real cryptography to mean anything.

`test_a_second_provider_implementation_resolves_the_same_account` is the Phase 3
verification item for §32.4's swappability claim, and it is the whole reason the
interface exists.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.identity import (
    JWKS_FETCH_TIMEOUT_SECONDS,
    LAUNCH_PROVIDER,
    SIGNING_ALGORITHMS,
    IdentityProvider,
    IdentityProviderNotConfiguredError,
    IdentityVerificationError,
    OidcIdentityProvider,
    VerifiedIdentity,
)
from eulen.accounts.models import DEFAULT_LANGUAGE, Language, UserIdentity
from eulen.accounts.service import create_account, find_by_identity
from eulen.security.abuse import RequestFingerprint

ISSUER = "https://identity.test/auth/v1"
AUDIENCE = "authenticated"
JWKS_URL = "https://identity.test/auth/v1/.well-known/jwks.json"
KEY_ID = "primary"


def _keypair() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks(*keys: tuple[str, rsa.RSAPrivateKey]) -> dict[str, Any]:
    """A JWKS document for `keys`, in the shape an OIDC provider publishes."""
    return {
        "keys": [
            {
                **jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True),
                "kid": key_id,
                "use": "sig",
                "alg": "RS256",
            }
            for key_id, key in keys
        ]
    }


def _token(
    key: rsa.RSAPrivateKey,
    *,
    kid: str = KEY_ID,
    issuer: str = ISSUER,
    audience: str = AUDIENCE,
    subject: str = "provider-subject-1",
    email: str = "student@example.edu.jo",
    email_verified: bool | None = True,
    issued_at: int | None = None,
    expires_in: int = 900,
    omit: tuple[str, ...] = (),
    user_metadata: object = None,
    app_metadata: object = None,
) -> str:
    claims: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "sub": subject,
        "email": email,
        "exp": int(time.time()) + expires_in,
        "iat": issued_at if issued_at is not None else int(time.time()),
    }
    if email_verified is not None:
        claims["email_verified"] = email_verified
    if user_metadata is not None:
        claims["user_metadata"] = user_metadata
    if app_metadata is not None:
        claims["app_metadata"] = app_metadata
    for name in omit:
        claims.pop(name, None)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def _provider(
    document: dict[str, Any],
    *,
    issuer: str | None = ISSUER,
    audience: str | None = AUDIENCE,
    jwks_url: str | None = JWKS_URL,
    cache_seconds: int = 600,
    on_fetch: Callable[[], None] | None = None,
) -> OidcIdentityProvider:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        if on_fetch is not None:
            on_fetch()
        return httpx2.Response(200, json=document)

    return OidcIdentityProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        provider=LAUNCH_PROVIDER,
        issuer=issuer,
        jwks_url=jwks_url,
        audience=audience,
        cache_seconds=cache_seconds,
    )


# ------------------------------------------------------------------ the interface ---


def test_the_launch_provider_is_a_stable_name_not_an_issuer_url() -> None:
    """§32.67: the value in `user_identities` must survive a project move.

    An issuer URL changes when a domain is re-pointed, and every identity row keyed on
    it would be orphaned — the re-keying the interface exists to prevent, arriving
    through the one table meant to absorb it.
    """
    assert "://" not in LAUNCH_PROVIDER


def test_only_asymmetric_algorithms_are_accepted() -> None:
    """The classic JWT confusion attack, closed by enumeration (§5.2).

    A token claiming `HS256` verified against a JWKS key would use the *public* key as
    an HMAC secret — and the public key is public. `none` is excluded by the same list.
    """
    assert set(SIGNING_ALGORITHMS) == {"RS256", "ES256"}
    assert "none" not in SIGNING_ALGORITHMS
    assert not any(algorithm.startswith("HS") for algorithm in SIGNING_ALGORITHMS)


def test_the_oidc_provider_satisfies_the_interface() -> None:
    key = _keypair()
    assert isinstance(_provider(_jwks((KEY_ID, key))), IdentityProvider)


# ------------------------------------------------------------------- verification ---


async def test_a_valid_token_returns_the_six_facts() -> None:
    """§5.2's contract: bearer token in, `(provider, subject, email, email_verified, issued_at,
    signed_up_in)`
    out — and nothing else, so no provider-shaped claim set escapes this boundary."""
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))
    issued_at = int(time.time()) - 60

    identity = await provider.verify(_token(key, issued_at=issued_at))

    assert identity == VerifiedIdentity(
        provider=LAUNCH_PROVIDER,
        subject="provider-subject-1",
        email="student@example.edu.jo",
        email_verified=True,
        issued_at=datetime.fromtimestamp(issued_at, UTC),
    )


@pytest.mark.parametrize(
    ("description", "build"),
    [
        ("wrong issuer", lambda key: _token(key, issuer="https://elsewhere.test")),
        ("wrong audience", lambda key: _token(key, audience="someone-else")),
        ("expired", lambda key: _token(key, expires_in=-1)),
        ("no subject", lambda key: _token(key, subject="")),
        ("no expiry", lambda key: _token(key, omit=("exp",))),
        ("no issue time", lambda key: _token(key, omit=("iat",))),
        ("no issuer claim", lambda key: _token(key, omit=("iss",))),
        ("no audience claim", lambda key: _token(key, omit=("aud",))),
        ("not a token at all", lambda _key: "not.a.token"),
    ],
)
async def test_a_token_is_rejected_for(
    description: str, build: Callable[[rsa.RSAPrivateKey], str]
) -> None:
    """Every rejection reason, and every one of them raising the same exception type.

    The `require` list is what makes the cases with a claim left out fail: a token
    *missing* `exp` passes an expiry check that has nothing to check, which is how
    "verified" quietly comes to mean "parsed".
    """
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))

    with pytest.raises(IdentityVerificationError):
        await provider.verify(build(key))


async def test_a_token_signed_by_another_key_is_rejected() -> None:
    """The signature is verified against the published key, not merely decoded."""
    published, attacker = _keypair(), _keypair()
    provider = _provider(_jwks((KEY_ID, published)))

    with pytest.raises(IdentityVerificationError):
        await provider.verify(_token(attacker))


@pytest.mark.parametrize(
    ("user_metadata", "expected"),
    [
        ({"locale": "ar"}, Language.AR),
        ({"locale": "en"}, Language.EN),
        ({"locale": "ar-JO"}, None),
        ({"locale": "AR"}, None),
        ({"locale": ["ar"]}, None),
        ({"name": "Student"}, None),
        ("ar", None),
        (None, None),
    ],
)
async def test_the_sign_up_language_is_read_from_user_metadata_only_when_exactly_ar_or_en(
    user_metadata: object, expected: Language | None
) -> None:
    """GoTrue carries `user_metadata` in every access token (`internal/tokens/service.go:84`);
    its `locale` is the language the student signed up in, and nothing else is guessed at."""
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))

    identity = await provider.verify(_token(key, user_metadata=user_metadata))

    assert identity.signed_up_in is expected


@pytest.mark.parametrize(
    ("app_metadata", "expected"),
    [
        ({"provider": "email", "providers": ["email"]}, Language.EN),
        # Signed up by email, Google linked since: the language is still the one they chose.
        ({"provider": "email", "providers": ["email", "google"]}, Language.EN),
        ({"provider": "google", "providers": ["google"]}, None),
        ({"provider": "facebook", "providers": ["facebook"]}, None),
    ],
)
async def test_an_oauth_providers_locale_is_not_the_students_choice(
    app_metadata: object, expected: Language | None
) -> None:
    """GoTrue merges Google's own `locale` into `user_metadata`. Read as Eulen's, it opened an
    Arabic student's account in English because their Google account is."""
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))

    identity = await provider.verify(
        _token(key, user_metadata={"locale": "en"}, app_metadata=app_metadata)
    )

    assert identity.signed_up_in is expected


async def test_a_missing_email_verified_claim_means_unverified() -> None:
    """§6.2's gate must not open because a provider does not publish the claim.

    Absent resolving to "verified" would hand every account the gate is for a pass.
    """
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))

    identity = await provider.verify(_token(key, email_verified=None))

    assert identity.email_verified is False


async def test_a_non_boolean_email_verified_claim_means_unverified() -> None:
    """`"true"` is a string, and a truthiness check would read it as proof."""
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))

    identity = await provider.verify(_token(key, email_verified="true"))  # type: ignore[arg-type]

    assert identity.email_verified is False


async def test_an_absent_email_claim_resolves_to_an_empty_address() -> None:
    """A provider that does not publish `email` is a provider, not a failure.

    The account still exists and is still identified by its subject; what is absent is
    an address, and §5.1's two checks then classify an empty domain as neither
    disposable nor institutional.
    """
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))

    identity = await provider.verify(_token(key, omit=("email",)))

    assert identity.email == ""


# ---------------------------------------------------------------- the JWKS cache ---


async def test_the_key_set_is_fetched_once_within_the_cache_window() -> None:
    """The JWKS endpoint must not be on the hot path of every request."""
    key = _keypair()
    fetches = 0

    def count() -> None:
        nonlocal fetches
        fetches += 1

    provider = _provider(_jwks((KEY_ID, key)), on_fetch=count)
    for _ in range(3):
        await provider.verify(_token(key))

    assert fetches == 1


async def test_an_unknown_key_id_triggers_one_refetch() -> None:
    """Key rotation is picked up without waiting out the cache (§5.2).

    The first fetch serves the old key set; the token is signed with a key published
    since. Only a refetch can distinguish that from a forgery, so one happens — and the
    refetch floor is what stops a flood of forged tokens turning this into an outbound
    amplifier.
    """
    rotated = _keypair()
    documents = [_jwks(("old", _keypair())), _jwks(("new", rotated))]
    fetches = 0

    def respond(_request: httpx2.Request) -> httpx2.Response:
        nonlocal fetches
        document = documents[min(fetches, len(documents) - 1)]
        fetches += 1
        return httpx2.Response(200, json=document)

    provider = OidcIdentityProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        provider=LAUNCH_PROVIDER,
        issuer=ISSUER,
        jwks_url=JWKS_URL,
        audience=AUDIENCE,
        cache_seconds=600,
    )

    identity = await provider.verify(_token(rotated, kid="new"))

    assert identity.subject == "provider-subject-1"
    assert fetches == 2


async def test_a_still_unknown_key_id_after_a_refetch_is_rejected() -> None:
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)))

    with pytest.raises(IdentityVerificationError):
        await provider.verify(_token(key, kid="never-published"))


async def test_a_failed_refresh_falls_back_to_the_cached_key_set() -> None:
    """A provider blip must not sign every student out, nor make every request wait for it.

    Key material does not stop being valid because a fetch failed, so the cached set is
    used until the endpoint answers again. While it does not, one request tries and the others
    go on, whether they arrive during the try or after it; and so with the refetch a key id
    nobody published asks for.
    """
    key = _keypair()
    document = _jwks((KEY_ID, key))
    calls = 0

    async def respond(_request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(200, json=document)
        await asyncio.sleep(0.01)
        return httpx2.Response(503)

    provider = OidcIdentityProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        provider=LAUNCH_PROVIDER,
        issuer=ISSUER,
        jwks_url=JWKS_URL,
        audience=AUDIENCE,
        # Expired as soon as it is fetched, so the next verification must attempt a refresh.
        cache_seconds=0,
    )
    await provider.verify(_token(key))

    during = await asyncio.gather(*(provider.verify(_token(key)) for _ in range(5)))
    after = await provider.verify(_token(key))

    assert {each.subject for each in (*during, after)} == {"provider-subject-1"}
    assert calls == 2

    for _ in range(3):
        with pytest.raises(IdentityVerificationError):
            await provider.verify(_token(key, kid="never-published"))
    assert calls == 3


async def test_a_new_key_is_asked_for_again_soon_after_a_refetch_that_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everybody who has signed in since the keys changed is refused until it is fetched."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        "eulen.accounts.identity.time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    rotated = _keypair()
    answers = [
        httpx2.Response(200, json=_jwks(("old", _keypair()))),
        httpx2.Response(503),
        httpx2.Response(200, json=_jwks(("new", rotated))),
    ]
    provider = OidcIdentityProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _: answers.pop(0))),
        provider=LAUNCH_PROVIDER,
        issuer=ISSUER,
        jwks_url=JWKS_URL,
        audience=AUDIENCE,
        cache_seconds=600,
    )
    for _ in range(2):
        with pytest.raises(IdentityVerificationError):
            await provider.verify(_token(rotated, kid="new"))
    assert len(answers) == 1

    clock.now += JWKS_FETCH_TIMEOUT_SECONDS

    assert (await provider.verify(_token(rotated, kid="new"))).subject == "provider-subject-1"


async def test_an_unavailable_jwks_endpoint_on_the_first_fetch_is_a_rejection() -> None:
    """With nothing cached there is no key to verify against, and a token that cannot be
    verified has not been verified."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    provider = OidcIdentityProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        provider=LAUNCH_PROVIDER,
        issuer=ISSUER,
        jwks_url=JWKS_URL,
        audience=AUDIENCE,
        cache_seconds=600,
    )

    with pytest.raises(IdentityVerificationError):
        await provider.verify(_token(_keypair()))


# -------------------------------------------------------------- misconfiguration ---


@pytest.mark.parametrize(
    ("issuer", "audience", "jwks_url"),
    [
        (None, AUDIENCE, JWKS_URL),
        (ISSUER, None, JWKS_URL),
        (ISSUER, AUDIENCE, None),
    ],
    ids=["no issuer", "no audience", "no jwks endpoint"],
)
async def test_an_incompletely_configured_provider_refuses_to_verify(
    issuer: str | None, audience: str | None, jwks_url: str | None
) -> None:
    """A deployment nobody can sign in to is a configuration failure, not a runtime
    state to degrade into — so it raises rather than rejecting every token, which would
    look identical to a client sending a bad one (§30.3)."""
    key = _keypair()
    provider = _provider(_jwks((KEY_ID, key)), issuer=issuer, audience=audience, jwks_url=jwks_url)

    assert provider.is_configured is False
    with pytest.raises(IdentityProviderNotConfiguredError):
        await provider.verify(_token(key))


def test_a_fully_configured_provider_reports_itself_configured() -> None:
    assert _provider(_jwks((KEY_ID, _keypair()))).is_configured is True


# ------------------------------------------------ the provider-swap verification ---


async def test_a_second_provider_implementation_resolves_the_same_account(
    session: AsyncSession,
) -> None:
    """§32.4's swappability claim, asserted rather than believed.

    This is the shape a real migration takes (§5.2): implement the interface once, then
    backfill `user_identities`. The account keeps its Eulen-owned UUID and every foreign
    key that references it, and the *only* table that changed is this one — which is the
    entire content of the claim that the identity provider is a launch choice rather than
    a lock-in.
    """
    fingerprint = RequestFingerprint(
        signal_hash=None, ip_hash="ip", asn=None, header_hash="headers"
    )
    user = await create_account(
        session,
        provider="launch-provider",
        subject="subject-under-launch",
        email="student@example.edu.jo",
        email_verified=True,
        fingerprint=fingerprint,
        now=datetime.now(UTC),
    )
    original_id = user.id

    session.add(
        UserIdentity(
            id=uuid.uuid4(),
            user_id=original_id,
            provider="replacement-provider",
            provider_subject="subject-under-replacement",
            linked_at=datetime.now(UTC),
        )
    )
    await session.flush()

    through_replacement = await find_by_identity(
        session, "replacement-provider", "subject-under-replacement"
    )

    assert through_replacement is not None
    assert through_replacement.id == original_id


@pytest.mark.parametrize(
    ("signed_up_in", "saved"),
    [(Language.AR, Language.AR), (Language.EN, Language.EN), (None, DEFAULT_LANGUAGE)],
)
async def test_the_account_keeps_the_language_its_student_signed_up_in(
    session: AsyncSession, signed_up_in: Language | None, saved: Language
) -> None:
    """§32.115: the sign-up language becomes the saved preference when the account is created,
    so an Arabic sign-up's later account emails stay Arabic; without one the default stands."""
    fingerprint = RequestFingerprint(
        signal_hash=None, ip_hash="ip", asn=None, header_hash="headers"
    )
    user = await create_account(
        session,
        provider=LAUNCH_PROVIDER,
        subject=f"subject-{uuid.uuid4().hex}",
        email="student@example.edu.jo",
        email_verified=True,
        fingerprint=fingerprint,
        now=datetime.now(UTC),
        signed_up_in=signed_up_in,
    )
    await session.flush()
    await session.refresh(user)

    assert user.preferred_language is saved
