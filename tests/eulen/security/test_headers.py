"""§21.7's transport and application hardening: CORS and the security-header set.

Three properties, and each is the one that would be wrong if this were boilerplate:

1. **CORS is explicitly configured, never permissive.** An empty allow-list means the
   middleware is not registered at all — a wildcard on an API that authenticates with a
   bearer token is an invitation for any page on the internet to make authenticated
   requests with a token it phished.
2. **The headers reach every product response**, including an error, and the CSP is
   relaxed only for FastAPI's own documentation pages.
3. **HSTS is sent only over TLS.** A header telling a browser to speak HTTPS to
   `localhost` for a year is extremely annoying to undo.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import PlainTextResponse

from config import Environment, load_settings
from config.base import AppSettings
from eulen.main import create_app
from eulen.security.headers import (
    ALLOWED_HEADERS,
    ALLOWED_METHODS,
    DOCUMENTATION_PATHS,
    HSTS_HEADER,
    SECURITY_HEADERS,
    SecurityHeadersMiddleware,
    cors_middleware,
)


def bare(*, origins: tuple[str, ...] = ()) -> TestClient:
    """A minimal application carrying only this module's middleware.

    Built rather than reusing the product application, so what is asserted is the
    middleware's own behaviour rather than a route's — and so a CORS-enabled configuration
    can be exercised without a settings profile that permits one.
    """
    app = FastAPI()

    @app.get("/thing")
    async def thing() -> PlainTextResponse:
        return PlainTextResponse("ok")

    app.add_middleware(SecurityHeadersMiddleware, documentation_paths=DOCUMENTATION_PATHS)
    cors_middleware(app, origins)
    return TestClient(app)


# --------------------------------------------------------------------- the headers ---


def test_every_security_header_reaches_a_product_response(client: TestClient) -> None:
    """The real application, on a real route."""
    response = client.get("/health")

    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value


def test_the_csp_forbids_framing_and_every_resource_load() -> None:
    """`frame-ancestors 'none'` is in the CSP rather than in `X-Frame-Options`, which the
    directive supersedes — two statements of one policy is one that can disagree."""
    policy = SECURITY_HEADERS["Content-Security-Policy"]

    assert "default-src 'none'" in policy
    assert "frame-ancestors 'none'" in policy


def test_the_documentation_pages_are_the_only_csp_exemption(client: TestClient) -> None:
    """`/docs` is a real HTML page that loads Swagger's own script, and `default-src 'none'`
    would leave it blank.

    A deliberate carve-out for two paths that serve no student data — every `/v1` response
    keeps the strict header.
    """
    for path in DOCUMENTATION_PATHS:
        assert "Content-Security-Policy" not in client.get(path).headers
    # And the exemption is by path, not by content type: a JSON route keeps it.
    assert "Content-Security-Policy" in client.get("/health").headers


def test_an_error_response_carries_the_headers_too(client: TestClient) -> None:
    """A `401` is a response a browser renders like any other."""
    response = client.get("/v1/me")

    assert response.status_code == 401
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_hsts_is_sent_over_tls_and_not_over_plaintext() -> None:
    """Meaningless over plaintext, and actively harmful on a development machine."""
    over_http = bare().get("http://testserver/thing")
    over_https = bare().get("https://testserver/thing")

    assert HSTS_HEADER not in over_http.headers
    assert "max-age=31536000" in over_https.headers[HSTS_HEADER]


def test_the_streaming_middleware_does_not_buffer() -> None:
    """A raw ASGI middleware rather than `BaseHTTPMiddleware`, because this application
    streams (§7.5).

    `BaseHTTPMiddleware` wraps the body in an anyio task pair, which buffers SSE and turns
    a chat turn that should arrive token by token into one that arrives at the end. Editing
    `http.response.start` leaves the body stream untouched — asserted here as the absence
    of the base class rather than by timing a stream.
    """
    from starlette.middleware.base import BaseHTTPMiddleware

    assert not issubclass(SecurityHeadersMiddleware, BaseHTTPMiddleware)


# ------------------------------------------------------------------------- CORS ---


def test_no_configured_origin_means_no_cors_middleware_at_all() -> None:
    """ "Not added" and "added with an empty list" behave identically for a browser, and the
    first is the honest statement: this deployment permits no cross-origin browser client.
    """
    response = bare().options(
        "/thing",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert "access-control-allow-origin" not in response.headers


def test_a_configured_origin_is_allowed_and_others_are_not() -> None:
    """§21.7: "CORS explicitly configured for the known client origins rather than left
    permissive"."""
    client = bare(origins=("https://eulen.ai",))

    allowed = client.options(
        "/thing",
        headers={
            "Origin": "https://eulen.ai",
            "Access-Control-Request-Method": "GET",
        },
    )
    refused = client.options(
        "/thing",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert allowed.headers["access-control-allow-origin"] == "https://eulen.ai"
    assert "access-control-allow-origin" not in refused.headers


def test_credentials_are_never_allowed() -> None:
    """Eulen authenticates with an `Authorization` header, never a cookie (§5.3).

    Turning credentials on would permit cookies this product does not use, and it is the
    one setting under which a misconfigured origin becomes a session-riding vulnerability.
    """
    response = bare(origins=("https://eulen.ai",)).options(
        "/thing",
        headers={
            "Origin": "https://eulen.ai",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert "access-control-allow-credentials" not in response.headers


def test_the_allowed_methods_are_the_ones_the_api_actually_offers() -> None:
    """A method list naming more than §26's surface offers would be a claim rather than a
    policy — `PUT` is absent because no route accepts one."""
    assert "PUT" not in ALLOWED_METHODS
    assert set(ALLOWED_METHODS) == {"GET", "POST", "PATCH", "DELETE", "OPTIONS"}


def test_the_allowed_request_headers_are_named_rather_than_wildcarded() -> None:
    """Each one is a header §26 actually defines, and the two signed machine surfaces are
    absent deliberately: an operator's tooling and Track A are not browsers.

    Exact on purpose. A preflight answers with this set, so a header missing from it is a
    route a browser cannot call at all — the request never leaves the page. `If-Match`
    and `X-Device-Signal` were both missing, and both are headers §16.2 and §6.3 define.
    """
    assert set(ALLOWED_HEADERS) == {
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "If-Match",
        "Last-Event-ID",
        "X-Device-Signal",
        "X-Turnstile-Token",
    }
    assert "X-Aimware-Signature" not in ALLOWED_HEADERS
    assert "X-Eulen-Admin-Signature" not in ALLOWED_HEADERS


def test_a_preflight_permits_the_headers_the_routes_require() -> None:
    """The wiring half: what the browser is actually told, not just what the constant says.

    A document save sends `If-Match`, and a first authenticated request sends the §6.3
    device signal. If the preflight does not name them, a browser strips both before the
    request is sent — and the server sees a save with no concurrency check, or a signup
    with no device signal, neither of which is an error it can report.
    """
    response = bare(origins=("https://eulen.ai",)).options(
        "/thing",
        headers={
            "Origin": "https://eulen.ai",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "if-match, x-device-signal",
        },
    )

    assert response.status_code == 200
    allowed = {
        name.strip().lower() for name in response.headers["access-control-allow-headers"].split(",")
    }
    assert {"if-match", "x-device-signal"} <= allowed


def test_the_default_profile_configures_no_origin() -> None:
    """The default is an empty allow-list, and that is the correct default rather than an
    oversight (§32.66: a deployment states what it permits)."""
    settings: AppSettings = load_settings(Environment.TEST)

    assert settings.cors_allowed_origins == ()


def test_a_configured_deployment_registers_the_middleware() -> None:
    """The wiring, end to end: `create_app` reads the setting and the policy is live."""
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"cors_allowed_origins": ("https://eulen.ai",)}
    )
    app: FastAPI = create_app(settings)

    with TestClient(app) as client:
        response = client.options(
            "/health",
            headers={
                "Origin": "https://eulen.ai",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert response.headers["access-control-allow-origin"] == "https://eulen.ai"
