"""`X-Eulen-Admin-Signature`: how an operator's tooling signs a request to a machine-only
surface — provisioning and the institutional lifecycle (§19.6, §32.101), the account export
(§25.4) and the community-skill review (§15.4).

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
"""

from __future__ import annotations

import hmac
import time
from hashlib import sha256
from typing import Final

from fastapi import Request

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


__all__ = [
    "OPERATOR_SIGNATURE_HEADER",
    "TOLERANCE_SECONDS",
    "material",
    "request_target",
    "verify_operator",
]
