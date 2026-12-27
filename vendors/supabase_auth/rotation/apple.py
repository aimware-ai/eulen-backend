"""Apple's OAuth client secret: minting it, and deciding when another is due.

The secret is a JWT, and Apple's documented rule is that it is signed with the team's ES256 key and
carries `iss` = the team id, `sub` = the Services ID the client signs in with, `aud` =
`https://appleid.apple.com`, and an `exp` at most six months after `iat`
(`developer.apple.com/documentation/sign_in_with_apple/generate_and_validate_tokens`). Nothing about
it is stored, so "rotating" it means minting the next one and putting it where the identity provider
reads it — and because two unexpired JWTs over the same claims are both valid at Apple, the change
has no gap in which sign-in is refused.

What this module deliberately does **not** do is rotate the Apple signing key itself. That key is
issued through Apple's developer portal and adding a second one is a portal action; the fingerprint
this module records is what makes a portal-issued key substitution visible in the audit trail.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Final

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

AUDIENCE: Final = "https://appleid.apple.com"
"""Apple's fixed `aud` for a client-secret JWT. Not configurable: it is not Eulen's to choose."""

MAX_LIFETIME_SECONDS: Final = 15_777_000
"""Six months, Apple's documented ceiling on a client secret's lifetime. A policy may be shorter."""


@dataclass(frozen=True, slots=True)
class ClientSecret:
    """One minted client secret, with what an audit record may say about it."""

    token: str
    key_id: str
    fingerprint: str
    issued_at: int
    expires_at: int


def fingerprint(private_key_pem: bytes) -> str:
    """A stable identity for the signing key, so a rotation is auditable without the key itself."""
    key = serialization.load_pem_private_key(private_key_pem, password=None)
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).hexdigest()[:16]


def usable(private_key_pem: bytes) -> bool:
    """Whether this is a key Apple could have issued: PEM that reads, on the curve ES256 signs with.

    A yes or no rather than the reason, which would be the reader's own error about private bytes.
    """
    try:
        key = serialization.load_pem_private_key(private_key_pem, password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        return False
    return isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP256R1)


def mint(
    private_key_pem: bytes,
    *,
    team_id: str,
    key_id: str,
    client_id: str,
    lifetime_seconds: int,
    issued_at: int | None = None,
) -> ClientSecret:
    """Mint a client secret that Apple's own rules will accept.

    `lifetime_seconds` is checked against Apple's ceiling rather than trusted, because a deployment
    that configures 200 days produces a secret Apple refuses at token exchange, and that failure
    surfaces as students unable to sign in rather than as a configuration error.
    """
    if lifetime_seconds > MAX_LIFETIME_SECONDS:
        raise ValueError(
            f"an Apple client secret may live at most {MAX_LIFETIME_SECONDS} seconds "
            f"(six months); {lifetime_seconds} would be refused by Apple"
        )
    if lifetime_seconds <= 0:
        raise ValueError("an Apple client secret must have a positive lifetime")
    issued = int(time.time()) if issued_at is None else issued_at
    token = jwt.encode(
        {
            "iss": team_id,
            "iat": issued,
            "exp": issued + lifetime_seconds,
            "aud": AUDIENCE,
            "sub": client_id,
        },
        private_key_pem,
        algorithm="ES256",
        headers={"kid": key_id},
    )
    return ClientSecret(
        token=token,
        key_id=key_id,
        fingerprint=fingerprint(private_key_pem),
        issued_at=issued,
        expires_at=issued + lifetime_seconds,
    )


def renew_due(secret: ClientSecret, *, now: int, renew_before_seconds: int) -> bool:
    """Whether the remaining life has fallen inside the margin a replacement is minted in."""
    return secret.expires_at - now <= renew_before_seconds


def verify(
    secret: ClientSecret,
    private_key_pem: bytes,
    *,
    team_id: str,
    client_id: str,
    now: int,
) -> list[str]:
    """Check a minted secret the way Apple will, returning why it would be refused.

    A JWT signing key can be checked against the running provider, because the provider publishes
    its key set; Apple has no such endpoint, and the only way to ask Apple whether it accepts a
    client secret is to attempt a sign-in with a real authorization code. So the gap is closed as
    far as it can be closed: signature, algorithm and every claim Apple requires are checked here,
    before the secret is written anywhere. A mint that fails is never installed, which leaves the
    provider on the previous secret — and a rollback is something Apple accepts, because that
    secret is still unexpired.
    """
    problems: list[str] = []
    try:
        public = (
            serialization.load_pem_private_key(private_key_pem, password=None)
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        claims = jwt.decode(
            secret.token,
            public,
            algorithms=["ES256"],
            audience=AUDIENCE,
            options={
                "require": ["iss", "sub", "aud", "exp", "iat"],
                # Both instants are this tool's own, and `now` below is the clock that judges them.
                "verify_exp": False,
                "verify_iat": False,
            },
        )
    except Exception as error:  # pyjwt raises a family of errors; any means "not usable"
        return [f"the minted client secret does not verify: {type(error).__name__}: {error}"]
    if claims.get("iss") != team_id:
        problems.append(f"iss is {claims.get('iss')!r}, not the team id {team_id!r}")
    if claims.get("sub") != client_id:
        problems.append(f"sub is {claims.get('sub')!r}, not the client id {client_id!r}")
    if int(claims.get("exp", 0)) <= now:
        problems.append("the minted client secret is already expired")
    if int(claims.get("exp", 0)) - int(claims.get("iat", 0)) > MAX_LIFETIME_SECONDS:
        problems.append("the minted client secret lives longer than Apple permits")
    return problems


def alarm(secret: ClientSecret, *, now: int, alarm_before_seconds: int) -> bool:
    """Whether a rotation that was due never happened, which is a failure rather than a schedule.

    The distinction is the whole point of not keeping a calendar: `renew_due` says "mint another
    now", and this says "nobody did", with enough life left to act on it.
    """
    return secret.expires_at - now <= alarm_before_seconds
