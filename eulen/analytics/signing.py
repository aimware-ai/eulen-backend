"""`X-Aimware-Signature`: Track A's published signing scheme, implemented exactly (§23.2).

**Track A owns the contract; Eulen implements it as published** (§23.2). Nothing here is
a choice — the header name, the format, the tolerance and the material that gets signed
are all fixed by `docs/integration-eulen.md`, and the only thing this module can get
wrong is the implementation.

Two rules carry the whole thing, and both are the kind that pass a happy-path test while
being wrong:

1. **The signature is computed over `f"{t}." + the raw body bytes`** — never over a
   re-serialization. Re-serializing a payload can reorder keys, change separator
   whitespace or normalise a number, and produce a different signature for identical
   content. So the bytes are computed once, signed, and sent; the same bytes the receiver
   verifies are the same bytes the sender hashed. §29.2 lists "signature computed over
   raw bytes" as a test that is not optional, and this is why.

2. **The timestamp is inside the signed material**, which is what makes a captured
   request stop being replayable after the 300-second tolerance. A timestamp beside the
   signature rather than under it is a timestamp an attacker edits.

**Verification is constant-time and single-outcome.** `compare_digest`, never `==`: an
early-exit comparison leaks how much of a guess was correct, which is enough to
reconstruct a signature one byte at a time. And every failure — absent secret, malformed
header, stale timestamp, wrong signature — returns the same `False`, because the caller
is a machine and the differences are useful only to someone attacking the surface.

**The same scheme authenticates §23.4's reconciliation endpoint**, which is deliberate:
one implementation to get right and one to review, rather than a second credential and a
second scheme for the counterpart of a feed that already has both.
"""

from __future__ import annotations

import hmac
import time
from hashlib import sha256
from typing import Final

SIGNATURE_HEADER: Final = "X-Aimware-Signature"
"""The header Track A's receiver reads, and the one Eulen's own reconciliation endpoint
requires (§23.2, §23.4)."""

TOLERANCE_SECONDS: Final = 300
"""§23.2's timestamp tolerance, in seconds.

Five minutes, as published. Wide enough for ordinary clock skew between two hosts,
narrow enough that a captured request is not replayable for long.
"""


def signature_header(secret: str, body: bytes, *, at: int | None = None) -> str:
    """The `t=<unix-ts>,v1=<hex hmac-sha256>` value for `body` (§23.2).

    `body` is the exact bytes that will be sent. Passing anything else — a dict, a string
    that will be encoded later, a payload that will be re-serialized by an HTTP client —
    is the failure mode rule 1 above exists to prevent, which is why this signature takes
    `bytes` and no other shape.
    """
    issued = int(time.time()) if at is None else at
    digest = hmac.new(secret.encode("utf-8"), f"{issued}.".encode() + body, sha256).hexdigest()
    return f"t={issued},v1={digest}"


def verify(secret: str | None, header: str | None, body: bytes, *, now: int | None = None) -> bool:
    """Whether `header` is a valid signature over `body` (§23.2, §23.4).

    **Every `v1=` value the header carries is tried, and one match accepts the request**
    — the published contract's verification step (§5 of `docs/integration-eulen.md`),
    which allows more than one during a secret rotation window. Reading only the last
    value would refuse a request the contract accepts, depending on the order the sender
    happened to write them in.

    Returns `False` for every failure, including an absent secret: a deployment with no
    shared secret configured has an *unavailable* reconciliation endpoint, never an open
    one (§32.44, §21.1).
    """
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

    expected = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + body, sha256).hexdigest()
    # Compared as bytes, not text. `compare_digest` raises `TypeError` on two strings that
    # are not ASCII-only, and a `v1=` value is whatever a caller wrote in the header — so a
    # malformed signature would be a 500 on an unauthenticated request rather than the one
    # `False` this function promises for every failure.
    expected_bytes = expected.encode("ascii")
    return any(
        hmac.compare_digest(expected_bytes, candidate.encode("utf-8")) for candidate in provided
    )


__all__ = ["SIGNATURE_HEADER", "TOLERANCE_SECONDS", "signature_header", "verify"]
