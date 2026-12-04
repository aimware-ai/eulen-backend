"""§21.7's transport and application hardening: CORS and strict security headers.

**CORS is explicitly configured for the known client origins and never left permissive**
(§21.7). The default is an empty allow-list, which is the correct default and not an
oversight: this API is consumed by Eulen's own clients at origins a deployment knows, and
a wildcard on an API that authenticates with a bearer token is an invitation for any page
on the internet to make authenticated requests with a token it phished. An empty list
means *no* cross-origin browser client — a same-origin deployment, or a native client,
neither of which CORS governs at all.

**`allow_credentials` is deliberately off.** Eulen authenticates with an `Authorization`
header, never a cookie (§5.3 — the identity provider issues the token and this backend
mints no session credential of its own). Turning credentials on would permit cookies this
product does not use, and it would make a wildcard origin impossible anyway — so leaving
it off costs nothing and closes the one configuration where a misconfigured origin becomes
a session-riding vulnerability.

**The headers are the small set that actually does something for a JSON API**, and each
one is here for a reason rather than as boilerplate:

| Header | What it stops |
|---|---|
| `X-Content-Type-Options` | A browser deciding a JSON error body is HTML and running it |
| `Referrer-Policy` | A `/v1/threads/{id}` path leaking into a third party's logs |
| `Cross-Origin-Opener-Policy` | A cross-origin opener keeping a handle on a Eulen window |
| `Content-Security-Policy` | Framing, and any resource load from an API response |
| `Strict-Transport-Security` | A downgrade to plaintext on a subsequent request |

**`frame-ancestors 'none'` is in the CSP rather than in `X-Frame-Options`**, which is
obsolete and which the CSP directive supersedes in every browser this product targets.
Both would be two statements of one policy, and the day they disagree is a day nobody
notices.

**HSTS is sent only where the request arrived over TLS.** A header telling a browser to
speak HTTPS to `localhost` for a year is how a developer machine breaks in a way that is
extremely annoying to undo, and the header is meaningless over plaintext anyway.

**The docs and the OpenAPI schema are exempt from the CSP where they are served.** `/docs`
is a real HTML page that loads Swagger's own script and stylesheet, and `default-src 'none'`
would leave it blank. That is a deliberate carve-out for two paths that serve no student data
rather than a relaxation of the policy: every `/v1` response keeps the strict header. The
application names the exempt paths when it adds the middleware, so a production deployment,
which serves neither path (`eulen/main.py`), exempts nothing and its `404` for either keeps
the strict header too.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SECURITY_HEADERS: Final[dict[str, str]] = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
}
"""Applied to every response this backend produces, except the documentation paths where they
are served."""

HSTS_HEADER: Final = "Strict-Transport-Security"
HSTS_VALUE: Final = "max-age=31536000; includeSubDomains"
"""One year, including subdomains. §21.7 requires TLS everywhere; this is the part a
browser can enforce on the deployment's behalf."""

SELF_POLICED_PATHS: Final[frozenset[str]] = frozenset({"/v1/notifications/unsubscribe"})
"""Paths whose route answers with an HTML page under a content policy of its own, which is kept
in place of `SECURITY_HEADERS`' rather than intersected with it — two policies would both be
enforced, and `default-src 'none'` would leave the page unstyled. Only for these paths, and only
when the route did set one: a response from them without a policy still gets the strict one.
The one entry is the notification unsubscribe page (§32.117), whose policy names its stylesheet
by hash and lets its form post to this origin and nothing else."""

DOCUMENTATION_PATHS: Final[frozenset[str]] = frozenset({"/docs", "/openapi.json"})
"""The two paths the strict CSP is not applied to, where the application serves them. See the
module docstring."""

ALLOWED_METHODS: Final[tuple[str, ...]] = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
"""The methods §26's surface actually uses, and no more: a method list that named more than the
API offers would be a claim rather than a policy. A method missing from it is a route a browser
cannot call at all — its preflight is refused before the request leaves the page — which is what
`PUT` was for sharing a thread with a study group and for dismissing an announcement until both
were checked against the mounted routes (`tests/eulen/accounts/test_authorization.py`)."""

ALLOWED_HEADERS: Final[tuple[str, ...]] = (
    "Authorization",
    "Content-Type",
    "Idempotency-Key",
    "If-Match",
    "Last-Event-ID",
    "X-Device-Signal",
    "X-Turnstile-Token",
)
"""Request headers a browser client is permitted to send.

Named rather than wildcarded, and each one is a header §26 actually defines:
`Idempotency-Key` on every mutating cost-incurring endpoint (§26.3), `Last-Event-ID` on
both SSE routes (§7.5), Turnstile's token at §6.3's checkpoints, `If-Match` on a document
save (§16.2's optimistic concurrency), and the client device signal §6.3 correlates.

**This list is a contract with every route, and a header missing from it is a route a
browser cannot call.** A preflight answers with this set, so a header absent here is one
the browser refuses to attach — the request never leaves the page, and the failure looks
exactly like the API being broken rather than like a CORS omission. `If-Match` was
missing and made document saves impossible from a browser; `X-Device-Signal` was missing
and silently cost §6.3 its device correlation for every browser signup, which is the
quiet kind of breakage: no error, just a signal that never arrives.

**The two signed machine surfaces are absent deliberately** — an operator's tooling and
Track A are not browsers, and a browser has no business sending either signature. So is
`CF-ASN`: the edge adds it to the request *after* it leaves the browser, so no preflight
ever asks for it, and allowing it here would let a page supply its own.

The test that asserts this set is exact, on purpose: adding a header is a decision about
what a browser may say to this API, and it should have to be made rather than drifted
into.
"""


class SecurityHeadersMiddleware:
    """Adds §21.7's headers to every response.

    A raw ASGI middleware rather than `BaseHTTPMiddleware`, because this application
    streams: `BaseHTTPMiddleware` wraps the response body in an anyio task pair, which
    buffers SSE and turns a chat turn that should arrive token by token into one that
    arrives at the end. Editing the `http.response.start` message leaves the body stream
    untouched.

    `documentation_paths` are the paths the CSP is not applied to: `DOCUMENTATION_PATHS` where
    the application serves its docs, and none where it does not.
    """

    def __init__(self, app: ASGIApp, *, documentation_paths: frozenset[str]) -> None:
        self.app = app
        self.documentation_paths = documentation_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        secure = str(scope.get("scheme", "")) == "https"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers: list[tuple[bytes, bytes]] = list(message.get("headers", []))
                own_policy = path in SELF_POLICED_PATHS and any(
                    header.lower() == b"content-security-policy" for header, _value in headers
                )
                for name, value in SECURITY_HEADERS.items():
                    if name == "Content-Security-Policy" and (
                        path in self.documentation_paths or own_policy
                    ):
                        continue
                    headers.append((name.lower().encode("latin-1"), value.encode("latin-1")))
                if secure:
                    headers.append(
                        (HSTS_HEADER.lower().encode("latin-1"), HSTS_VALUE.encode("latin-1"))
                    )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def cors_middleware(app: FastAPI, origins: Sequence[str], *, origin_regex: str | None) -> None:
    """Register §21.7's CORS policy, or none at all where no origin is configured.

    **No origins means the middleware is not added**, rather than added with an empty list.
    The two behave identically for a browser, and not adding it is the honest statement:
    this deployment permits no cross-origin browser client, and there is no middleware
    sitting in the stack implying otherwise.

    `origin_regex` admits origins that cannot be listed ahead of time — a pull request's
    preview of the web client — alongside the exact list (`cors_allowed_origin_regex`); `None`
    is Starlette's own default and admits nothing. Either one alone is enough to add the
    middleware.
    """
    if not origins and origin_regex is None:
        return
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(origins),
        allow_origin_regex=origin_regex,
        allow_credentials=False,
        allow_methods=list(ALLOWED_METHODS),
        allow_headers=list(ALLOWED_HEADERS),
        expose_headers=list(EXPOSED_HEADERS),
        max_age=600,
    )


EXPOSED_HEADERS: Final[tuple[str, ...]] = (
    "X-Correlation-ID",
    "Retry-After",
    "Content-Language",
    "Link",
    "X-Next-Cursor",
)
"""The response headers a cross-origin browser client may read (§21.7).

`Last-Event-ID` is a *request* header a browser sends on an SSE reconnect, but the id itself
travels in the event stream — so what is exposed is the correlation id an operator quotes in a
support conversation, and `Retry-After`, which a `429` sends to say when to come back
(`errors.rate_limited`): unexposed, a browser client cannot read it and falls back to guessing.
`Content-Language` names the language of the text a response resolved
(`accounts.content_language`); the Fetch standard already lists it as a CORS-safelisted response
header, and it is named here so the policy states every header a client relies on rather than
leaving one to the standard's list.

`Link` and `X-Next-Cursor` announce a list's next page (`services.pagination.announce`). The
Library, Writer documents, card sets and Council sessions answer with a bare array and put the
next page only there, so a browser client that cannot read them sees every list end at its
first page. `X-Next-Cursor` is `pagination.NEXT_CURSOR_HEADER`, which this package sits beneath
and cannot import; `tests/eulen/security/test_headers.py` holds the two names together."""


__all__ = [
    "ALLOWED_HEADERS",
    "ALLOWED_METHODS",
    "DOCUMENTATION_PATHS",
    "EXPOSED_HEADERS",
    "HSTS_HEADER",
    "HSTS_VALUE",
    "SECURITY_HEADERS",
    "SELF_POLICED_PATHS",
    "SecurityHeadersMiddleware",
    "cors_middleware",
]
