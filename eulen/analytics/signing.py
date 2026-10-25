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

**Verification is not here.** The `GET` this header also travels on is Eulen's own §23.4
endpoint, and it signs the whole request — method, path and raw query, then the body
(`eulen.security.signed_requests.verify_operator`, founder 2026-10-25). §23.2's body-only
material is right for a feed with one fixed endpoint and wrong for a read whose subject is
its query string: body-only, every signed `GET` was a valid read of any range for five
minutes. Eulen has no inbound webhook, so nothing verifies §23.2's form: the verifier that
used to live here was removed with the change rather than kept beside the one that runs.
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


__all__ = ["SIGNATURE_HEADER", "TOLERANCE_SECONDS", "signature_header"]
