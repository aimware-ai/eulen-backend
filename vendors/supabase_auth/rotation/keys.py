"""The JWT signing keys, as a state machine with the deadlines that make it safe.

GoTrue's rules, read from `internal/conf/jwk.go` rather than assumed: the key set is a JSON array of
JWKs; the set must contain exactly one key whose `key_ops` includes `sign` and it is that key which
signs every new token; every key in the set has its public half published at
`/.well-known/jwks.json`; and a key whose `key_ops` is only `verify` is still usable to verify a
token that names it. Three states follow from those rules, and each deadline in them exists to cover
one window in which something already in the world still depends on the key being there:

* `pending` — published, not signing. It waits `propagation_seconds` before it may be promoted, so
  that a client which caches the JWKS has had a chance to fetch it before a token names it. Without
  this window, a client holding a cached document sees a `kid` it has never heard of.
* `active` — signs. Promoted only from `pending`, which is what makes the previous sentence true.
* `retiring` — was active, no longer signs, still published. It stays for `overlap_seconds`, which
  must exceed the longest life a token it signed can still have: the access-token lifetime, plus the
  identity provider's own JWKS cache, plus clock skew. Dropping it earlier is the one way a rotation
  can break a request that was working.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

PENDING: Final = "pending"
ACTIVE: Final = "active"
RETIRING: Final = "retiring"
STATES: Final = (PENDING, ACTIVE, RETIRING)

ALGORITHM: Final = "ES256"
"""What Eulen accepts (`RS256` and `ES256`) and what the bake-off proved end to end. ES256 because a
P-256 key and its signature are a fraction of an RSA key's size on every token."""


@dataclass(frozen=True, slots=True)
class SigningKey:
    """One key in the set, with the deadlines that govern its transitions.

    `private_jwk` is the tool's own copy, and it is absent once a key stops signing — a private half
    that no longer signs has no reason to exist inside the identity provider's memory.
    """

    kid: str
    state: str
    created_at: int
    promote_at: int | None
    retire_after: int | None
    public_jwk: dict[str, Any]
    private_jwk: dict[str, Any] | None

    def emitted(self) -> dict[str, Any]:
        """What GoTrue is given for this key: the private half only while it signs.

        A key that is not signing is emitted as a public, verify-only JWK, whatever it arrived as:
        a key adopted from a provider that published its *signing* key must not reach GoTrue still
        carrying `sign`, because GoTrue refuses a set with two signing keys.
        """
        if self.state == ACTIVE:
            if self.private_jwk is None:
                raise ValueError(f"the active key {self.kid} has no private half to sign with")
            return dict(self.private_jwk)
        emitted = {name: value for name, value in self.public_jwk.items() if name != "d"}
        emitted["use"] = "sig"
        emitted["key_ops"] = ["verify"]
        return emitted


def generate(kid: str, *, created_at: int) -> SigningKey:
    """A new P-256 key, active and signing, for the first set a deployment is given."""
    key = ec.generate_private_key(ec.SECP256R1())
    private: dict[str, Any] = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key))
    private.update(kid=kid, alg=ALGORITHM, use="sig", key_ops=["sign", "verify"])
    public = {name: value for name, value in private.items() if name != "d"}
    public["key_ops"] = ["verify"]
    return SigningKey(
        kid=kid,
        state=ACTIVE,
        created_at=created_at,
        promote_at=None,
        retire_after=None,
        public_jwk=public,
        private_jwk=private,
    )


def new_kid() -> str:
    return str(uuid.uuid4())


def legacy_hmac_jwk(secret: bytes) -> dict[str, Any]:
    """The symmetric entry Supabase's own self-hosting tooling appends to the set.

    It is not a signing key (no `key_ops`, so the single-signing-key rule is untouched) and it is
    never published: GoTrue's JWKS handler skips `oct` keys. What it does is put HS256 into the
    methods GoTrue will *validate*, which is what lets a token signed with `GOTRUE_JWT_SECRET` —
    the credential for the admin API — be accepted at all. Without it, a service whose key set is
    asymmetric-only answers every admin call with `signing method HS256 is invalid`, and the
    operations that need the admin API (deleting a student's identity record on an erasure request
    among them) have no credential that works.
    """
    return {
        "kty": "oct",
        "k": base64.urlsafe_b64encode(secret).rstrip(b"=").decode("ascii"),
        "alg": "HS256",
    }


def keyset_json(keys: Sequence[SigningKey], *, legacy_hmac: bytes | None = None) -> str:
    """`GOTRUE_JWT_KEYS`. Raises if the set would not satisfy GoTrue's own validation."""
    assert_single_signing_key(keys)
    order = {ACTIVE: 0, PENDING: 1, RETIRING: 2}
    ordered = sorted(keys, key=lambda key: (order[key.state], key.created_at, key.kid))
    emitted = [key.emitted() for key in ordered]
    if legacy_hmac:
        emitted.append(legacy_hmac_jwk(legacy_hmac))
    return json.dumps(emitted)


def assert_single_signing_key(keys: Sequence[SigningKey]) -> None:
    """`JwtKeysDecoder.Validate` refuses a set with anything but one sign key; so does this."""
    signing = [key.kid for key in keys if key.state == ACTIVE]
    if len(signing) != 1:
        raise ValueError(
            f"a key set must contain exactly one signing key, and this one has {len(signing)}: "
            f"{signing}"
        )
    emitted = json.dumps([key.emitted() for key in keys])
    if '"sign"' not in emitted:
        raise ValueError("the emitted key set contains no signing key")
    kids = [key.kid for key in keys]
    if len(set(kids)) != len(kids):
        raise ValueError(f"a key set must have distinct kids: {kids}")


def active(keys: Sequence[SigningKey]) -> SigningKey:
    return next(key for key in keys if key.state == ACTIVE)


def find(keys: Sequence[SigningKey], kid: str) -> SigningKey:
    return next(key for key in keys if key.kid == kid)


def publish(keys: Sequence[SigningKey], *, now: int, promote_at: int) -> list[SigningKey]:
    """Add a key in `pending` — in the JWKS, not yet signing."""
    if any(key.state == PENDING for key in keys):
        raise ValueError("a key is already pending promotion")
    return [
        *keys,
        replace(generate(new_kid(), created_at=now), state=PENDING, promote_at=promote_at),
    ]


def promote(keys: Sequence[SigningKey], *, now: int, overlap_seconds: int) -> list[SigningKey]:
    """Make the pending key the signer and start the previously active key's overlap.

    A key already inside its overlap is carried through unchanged, and there can be more
    than one: a retiree exists so the tokens it signed stay verifiable, and a later
    retirement cannot cancel an earlier promise. An earlier version refused to promote while
    any key was inside its overlap, because it replaced the whole set — which made a
    deployment whose overlap outlasts its key lifetime fail every promotion for as long as
    the overlap lasted. The proof's timings reached that, and it is the difference between a
    schedule and an outage.
    """
    pending = next(key for key in keys if key.state == PENDING)
    previous = active(keys)
    # The private half goes with the signing duty: a key that no longer signs has no reason to leave
    # material behind, in this tool's state or in the identity provider's memory.
    retiring = replace(
        previous, state=RETIRING, retire_after=now + overlap_seconds, private_jwk=None
    )
    promoted = replace(pending, state=ACTIVE, promote_at=None, retire_after=None)
    carried = [key for key in keys if key.kid not in {pending.kid, previous.kid}]
    return [promoted, retiring, *carried]


def drop_due(keys: Sequence[SigningKey], *, now: int) -> tuple[list[SigningKey], list[str]]:
    """Remove retiring keys whose overlap has elapsed; return the set and the kids removed."""
    dropped = [
        key.kid
        for key in keys
        if key.state == RETIRING and key.retire_after is not None and key.retire_after <= now
    ]
    return [key for key in keys if key.kid not in dropped], dropped


def adopt(
    keys: Sequence[SigningKey],
    published: Sequence[Mapping[str, Any]],
    *,
    now: int,
    overlap_seconds: int,
) -> tuple[list[SigningKey], list[str]]:
    """Take in keys the provider is publishing that this tool did not mint.

    The first write of a rotation replaces the whole key set. Without this, a deployment whose
    provider was signing with a key the tool had never seen would stop publishing that key on the
    tool's first write, and every token already issued under it would be refused as an unknown key
    for as long as those tokens lived — an outage caused by the tool that exists to prevent one.
    So an adopted key is treated exactly like a key that has just stopped signing: published, with
    no private material, and dropped once the overlap covering the tokens it signed has elapsed.

    Its `created_at` is the moment of adoption, the earliest this tool can honestly speak to about a
    key it did not create. An adopted key also starts inside its overlap, so the next promotion
    carries it along rather than replacing it: `promote` preserves every key that is still inside
    its overlap, and a set with two retirees is perfectly representable.
    """
    known = {key.kid for key in keys}
    adopted = [
        SigningKey(
            kid=str(jwk["kid"]),
            state=RETIRING,
            created_at=now,
            promote_at=None,
            retire_after=now + overlap_seconds,
            public_jwk=dict(jwk),
            private_jwk=None,
        )
        for jwk in published
        if jwk.get("kid") and str(jwk["kid"]) not in known
    ]
    return [*keys, *adopted], [key.kid for key in adopted]


def retire_now(
    keys: Sequence[SigningKey], *, kids: Sequence[str], now: int
) -> tuple[list[SigningKey], list[str]]:
    """Stop trusting a key at once, for the case the overlap is not a feature.

    The overlap exists so tokens signed by a key that has stopped signing stay verifiable. That is
    the right default and the wrong answer to a key somebody believes is compromised, where every
    remaining second of publication is a second an attacker's forgery verifies. Setting a key's
    retirement to now makes the next `drop_due`, in the same planning pass, remove it from the
    document — after which the reload that follows cannot publish it again.

    Refused for the signing key, and refused for a key that has not signed yet. Dropping the signer
    would leave nothing to sign with until a replacement is promoted, so the sequence is: rotate
    first (`apply --force` publishes a replacement, the next pass promotes it), then retire the old
    kid. Half-done is worse than refused, so it is refused.
    """
    known = {key.kid for key in keys}
    unknown = [kid for kid in kids if kid not in known]
    if unknown:
        raise ValueError(f"no such key: {', '.join(unknown)}")
    signing = active(keys).kid
    if signing in kids:
        raise ValueError(
            f"{signing} is the key that signs; publish and promote a replacement first "
            "(`apply --force`, then the next pass), and retire this kid afterwards"
        )
    pending = [key.kid for key in keys if key.state == PENDING]
    if any(kid in pending for kid in kids):
        raise ValueError(
            "a key that is waiting to be promoted is cancelled by dropping it, not by retiring it"
        )
    return [replace(key, retire_after=now) if key.kid in kids else key for key in keys], list(kids)


def rotation_due(keys: Sequence[SigningKey], *, now: int, key_lifetime_seconds: int) -> bool:
    """Whether the signing key is old enough that the next one should be published."""
    if any(key.state == PENDING for key in keys):
        return False
    return now - active(keys).created_at >= key_lifetime_seconds


def promotion_due(keys: Sequence[SigningKey], *, now: int) -> bool:
    return any(
        key.state == PENDING and key.promote_at is not None and key.promote_at <= now
        for key in keys
    )


def overlap_seconds(
    *, access_token_lifetime: int, jwks_cache_ttl: int, clock_skew: int = 60
) -> int:
    """How long a key that has stopped signing must stay published.

    The longest-lived token it signed is still valid for `access_token_lifetime`; a verifier may not
    learn the key changed until its JWKS cache expires; and two machines' clocks disagree by up to
    `clock_skew`. The sum is the only interval in which dropping the key is safe.
    """
    if min(access_token_lifetime, jwks_cache_ttl) < 0:
        raise ValueError("lifetimes are not negative")
    return access_token_lifetime + jwks_cache_ttl + clock_skew


def summary(keys: Sequence[SigningKey], *, now: int) -> list[dict[str, Any]]:
    """What `status` reports per key: its identity and state, and the deadline that governs it."""
    return [
        {
            "kid": key.kid,
            "state": key.state,
            "age_seconds": now - key.created_at,
            "promote_in_seconds": None if key.promote_at is None else key.promote_at - now,
            "retires_in_seconds": None if key.retire_after is None else key.retire_after - now,
        }
        for key in sorted(keys, key=lambda key: key.created_at)
    ]


def as_state(key: SigningKey) -> dict[str, Any]:
    """The state file's shape. It carries private material, so the file it lives in is 0600."""
    return {
        "kid": key.kid,
        "state": key.state,
        "created_at": key.created_at,
        "promote_at": key.promote_at,
        "retire_after": key.retire_after,
        "public_jwk": key.public_jwk,
        "private_jwk": key.private_jwk,
    }


def from_state(raw: Mapping[str, Any]) -> SigningKey:
    """Rebuild a key from the state file, refusing anything that is not a key this module wrote."""
    state = str(raw["state"])
    if state not in STATES:
        raise ValueError(f"{state!r} is not one of {STATES}")
    public = raw["public_jwk"]
    private = raw["private_jwk"]
    if not isinstance(public, dict):
        raise ValueError("public_jwk must be an object")
    if private is not None and not isinstance(private, dict):
        raise ValueError("private_jwk must be an object or null")
    promote_at = raw.get("promote_at")
    retire_after = raw.get("retire_after")
    return SigningKey(
        kid=str(raw["kid"]),
        state=state,
        created_at=int(raw["created_at"]),
        promote_at=None if promote_at is None else int(promote_at),
        retire_after=None if retire_after is None else int(retire_after),
        public_jwk={str(name): value for name, value in public.items()},
        private_jwk=None
        if private is None
        else {str(name): value for name, value in private.items()},
    )
