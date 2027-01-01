"""A byte bound on every request body, applied before any endpoint reads it (§21.7's
transport hardening, numbat F4).

**Why a bound at all.** Some handlers read a whole body *before* anything has authenticated
the caller: the Stripe webhook, the identity provider's send-email hook and the signed surfaces
under `/internal/` verify a signature over the raw bytes, and a notification email's one-click
unsubscribe is posted by a mail provider that has no session. An unbounded read is an
unbounded allocation — measured at 256 MiB of attacker-shaped body the peak traced memory was
1 GiB, and even the rejection that the logic would eventually reach happened only after every
byte had been buffered. The bound lives at the ASGI layer, on the stream itself: a body that
declares a length over its cap is refused `413` before a byte is read, and a body that declares
no length is counted as it arrives and cut off the moment it crosses.

**A cap per population, because one cannot be right for them all.** The ordinary API
accepts Writer documents and card sets whose declared bounds reach several megabytes, so the
default is 16 MiB and a smaller number there would refuse requests the product accepts today.
The pre-authentication readers are the opposite case — a Stripe event is tens of kilobytes
and a signed administrative request is a few — so those prefixes get caps far below the
default and still well above anything they legitimately carry. That tightness is the point of the
split: it keeps the unauthenticated read small regardless of what the default has to be.

**Starlette's responder is the mechanism; this module is only the per-path choice.**
`RequestBodyLimitMiddleware` from `starlette.middleware.body_limit` (1.6.0) counts the
stream, answers `413` with a plain body and never truncates; the class below selects one of
its instances by request path, because the library middleware takes its cap at construction
and the selection is the one part FastAPI's `build_middleware_stack` override does not already
provide (`app.max_body_size` on a FastAPI application is inert — measured).

**The `413` is a plain body, and that is the contract rather than an omission.** A refusal
made before routing exists belongs to the same class of answer as FastAPI's own `422`
(`{"detail": …}`, a shape deliberately never overridden) and Starlette's rejected preflight
(`400`, plain text): the application's error envelope (`accounts.errors`) is what *the
application* renders where it raises, and this package is written never to decide what a
student is told — it is kept free of any dependency on `accounts` so that it cannot
(`security/__init__.py`). A client's typed recovery for a body it sent remains the
application's own `413` codes (`context_too_large`, `attachment_too_large`); this transport
bound precedes those refusals and never replaces them. The status, the correlation id and
the security headers are what this layer owes, and `tests/eulen/test_body_limits.py` pins
exactly that.
"""

from __future__ import annotations

from typing import Final

from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

MAX_BODY_BYTES: Final = 16 * 1024 * 1024
"""The default cap, sized from the product's own declared bounds rather than from taste.

`document_content_max_bytes` alone is 2,000,000 bytes of canonical content — a wire body of
two to four times that once JSON-encoded — and a card-set create's declared bounds sum to
roughly 8 MB. Sixteen mebibytes is twice the widest of those, so no request the models can
describe is refused for its size, while nothing unbounded remains: a body is either under
the cap or answered `413` without being read whole.
"""

INTERNAL_BODY_BYTES: Final = 256 * 1024
"""The cap for `/internal/*`: the signed administrative surfaces and §25.4's internal
analytics and reconciliation routes.

Their legitimate bodies are a few kilobytes at most (`ProvisionRequest` is a name, a tier, a
seat count and identifiers), and every one of them is read raw *before* the signature over
it is checked — so the cap sits far above what honest callers send and far below what an
unauthenticated one could otherwise spend.
"""

WEBHOOK_BODY_BYTES: Final = 1024 * 1024
"""The cap for a payment processor's webhook, whose whole body is buffered before the
signature over it is verified (§19.2).

A real event is tens to hundreds of kilobytes; one mebibyte is an order of magnitude above
that. Neither Stripe nor Dodo Payments publishes a hard ceiling for webhook payloads, so this
is a policy number rather than a protocol one — chosen so that no plausible event is refused,
and raised in one line if one ever is.
"""

ACCOUNT_EMAIL_BODY_BYTES: Final = 64 * 1024
"""The cap for the identity provider's send-email hook (§32.115), whose whole body is buffered
before its signature is verified.

The body is one user record and one message's fields: a few kilobytes, the largest part being the
student's provider identities and the metadata the client sent at sign-up. Sixty-four kibibytes is
an order of magnitude above that, and a sign-up whose own metadata exceeds it is refused at the hook
rather than buffered — the identity provider then fails that sign-up, which is the right answer for
a record nobody's interface writes.
"""

UNSUBSCRIBE_BODY_BYTES: Final = 4 * 1024
"""The cap for a notification email's one-click unsubscribe (§32.117), whose body is read before
anything but its token is known: RFC 8058's `List-Unsubscribe=One-Click`, twenty-six bytes, or the
same field as a small multipart form. Four kibibytes holds either with room for a provider's
boundary and headers."""

KIT_FILE_BODY_BYTES: Final = 26 * 1024 * 1024
"""The cap for an upload through the Eulen Kit (§16.7), the one route whose body is a file: the
largest document ingestion reads, twenty-five mebibytes, and room for the form around it. Its key
is checked before a byte of it is read."""

LIMITS: Final = (
    ("/kit/v1/files", KIT_FILE_BODY_BYTES),
    ("/v1/notifications/unsubscribe", UNSUBSCRIBE_BODY_BYTES),
    ("/webhooks/stripe", WEBHOOK_BODY_BYTES),
    ("/webhooks/dodo", WEBHOOK_BODY_BYTES),
    ("/webhooks/account-email", ACCOUNT_EMAIL_BODY_BYTES),
    ("/internal/", INTERNAL_BODY_BYTES),
)
"""Path prefixes with a cap of their own, first match wins.

Prefix matching rather than a list of exact routes, because the bound is a property of the
*population* that reaches those prefixes — every route under `/internal/` is a signed
machine surface — so a route added there later inherits the cap rather than opting into it.
`/internal/` ends in the separator deliberately: `/internalised/...` is a different path and
keeps the default.
"""


class BodyLimitMiddleware:
    """Applies the right body cap to each request, before routing.

    One `RequestBodyLimitMiddleware` per distinct cap, chosen per request by path. The
    Starlette responder builds its own per-request state, so the instances here are shared
    and nothing is allocated per request beyond what the responder already allocates.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._default = RequestBodyLimitMiddleware(app, MAX_BODY_BYTES)
        self._capped = tuple(
            (prefix, RequestBodyLimitMiddleware(app, cap)) for prefix, cap in LIMITS
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limiter = self._default
        if scope["type"] == "http":
            path = str(scope.get("path", ""))
            for prefix, candidate in self._capped:
                if path.startswith(prefix):
                    limiter = candidate
                    break
        await limiter(scope, receive, send)


__all__ = [
    "ACCOUNT_EMAIL_BODY_BYTES",
    "INTERNAL_BODY_BYTES",
    "KIT_FILE_BODY_BYTES",
    "LIMITS",
    "MAX_BODY_BYTES",
    "UNSUBSCRIBE_BODY_BYTES",
    "WEBHOOK_BODY_BYTES",
    "BodyLimitMiddleware",
]
