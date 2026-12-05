"""`X-Eulen-Admin-Signature`: how an operator's tooling signs a request to a machine-only
surface — provisioning and the institutional lifecycle (§19.6, §32.101), the account export
(§25.4), the announcements operators publish (D28) and profile-picture moderation (§16.6).

**The signed material is the whole request, not only its body** (founder, 2026-10-22):

    f"{t}.{METHOD} {target}." + raw body bytes

where `target` is the path and, if there is one, `?` and the raw query string exactly as
sent. §23.2's scheme signs `f"{t}." + body` alone, which is right for Track A's feed — one
fixed endpoint, so the body is all a request has to say — and wrong here, where the thing
acted on is in the path: a captured signed `POST …/institutions/A/renew` was a valid
`POST …/institutions/B/renew` for the rest of its five minutes, and an empty-body `GET` of one
institution's history read any other's. Binding the method and target makes a signature
mean one request. Track A's own scheme is unchanged (`eulen.analytics.signing`); it is Track
A's published contract, not Eulen's to extend.

Everything else is §23.2's, for its reasons: HMAC-SHA256, hex, a 300-second tolerance on a
timestamp inside the signed material, constant-time comparison, every `v1=` value tried (so
a secret can be rotated), and one `False` for every failure, an absent secret included —
absent means unavailable, never open (§32.44, §21.1).

**One verifier for every operator surface** (`verify_operator`). All sixteen signed machine
routes — provisioning and the institutional lifecycle in `billing`, the announcements in
`retention`, picture moderation in `agent`, analytics' reconciliation and account export — check
against this one function, each with exactly one check. Each surface supplies its own secret:
billing, `retention` and `agent` declare the dependency with `operator_signature`, so the
check, its log line and its bare `401` are one implementation rather than one copy per surface;
analytics' `require_track_a` and
`require_operator` call `verify_operator` directly, then apply the per-credential rate limit,
which fails closed with `503` (founder, 2026-10-25) — the reconciliation read verifies with
Track A's secret (`EULEN_MODULAR_MONOLITH.md` B9).
"""

from __future__ import annotations

import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Annotated, Final

from fastapi import Header, HTTPException, Request, status

logger = logging.getLogger(__name__)

OPERATOR_SIGNATURE_HEADER: Final = "X-Eulen-Admin-Signature"
"""The header an operator surface reads, in `t=<unix-ts>,v1=<hex hmac-sha256>` format."""

TOLERANCE_SECONDS: Final = 300
"""How far a request's timestamp may be from now — §23.2's own tolerance."""


def request_target(request: Request) -> str:
    """The path and raw query string a request was sent to, as its signature covers them."""
    query = request.url.query
    return f"{request.url.path}?{query}" if query else request.url.path


def material(timestamp: str, method: str, target: str, body: bytes) -> bytes:
    """The bytes a signature is computed over. See the module docstring."""
    return f"{timestamp}.{method.upper()} {target}.".encode() + body


def verify_operator(
    secret: str | None,
    header: str | None,
    *,
    method: str,
    target: str,
    body: bytes,
    now: int | None = None,
) -> bool:
    """Whether `header` is a valid signature over this exact request."""
    if secret is None or header is None:
        return False

    timestamp: str | None = None
    provided: list[str] = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            timestamp = value
        elif name == "v1":
            provided.append(value)
    if timestamp is None or not provided:
        return False

    try:
        issued = int(timestamp)
    except ValueError:
        return False
    instant = int(time.time()) if now is None else now
    if abs(instant - issued) > TOLERANCE_SECONDS:
        return False

    expected = hmac.new(
        secret.encode("utf-8"), material(timestamp, method, target, body), sha256
    ).hexdigest()
    # `compare_digest`, never `==`: an early-exit comparison leaks how much of a guess was
    # correct, and that is enough to reconstruct a signature one byte at a time. Compared as
    # bytes, because `compare_digest` raises `TypeError` on two strings that are not both
    # ASCII, and a `v1=` value is whatever an unauthenticated caller wrote in the header.
    expected_bytes = expected.encode("ascii")
    return any(
        hmac.compare_digest(expected_bytes, candidate.encode("utf-8")) for candidate in provided
    )


type SecretOf = Callable[[Request], str | None]
"""Where a surface's secret is read from, per request — its runtime's settings, typically."""


def operator_signature(secret_of: SecretOf, *, surface: str) -> Callable[..., Awaitable[None]]:
    """A FastAPI dependency refusing anything that is not a valid signed request to `surface`,
    signed with the secret `secret_of` reads.

    A **dependency**, not the first line of each handler, and that placement is the point:
    FastAPI resolves dependencies before it validates a request body, so an unsigned call is
    refused before its payload is parsed. Verifying inside the handler would let an unsigned
    caller learn the schema from a `422` — the same leak §5.3's authorization sweep asserts
    against for every `/v1` route.

    One outcome for every failure — absent secret, absent or malformed header, stale
    timestamp, wrong signature — because the caller is a machine and the differences between
    those cases are useful only to someone attacking the surface. A bare status, with no typed
    bilingual body: the caller is an operator's tooling, not a student, and these surfaces are
    outside the product API whose error envelope §26.3 defines.
    """

    async def require(
        request: Request,
        signature: Annotated[str | None, Header(alias=OPERATOR_SIGNATURE_HEADER)] = None,
    ) -> None:
        secret = secret_of(request)
        body = await request.body()
        if not verify_operator(
            secret,
            signature,
            method=request.method,
            target=request_target(request),
            body=body,
        ):
            logger.warning("Signed request refused", extra={"surface": surface})
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    return require


__all__ = [
    "OPERATOR_SIGNATURE_HEADER",
    "TOLERANCE_SECONDS",
    "SecretOf",
    "material",
    "operator_signature",
    "request_target",
    "verify_operator",
]
