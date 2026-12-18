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

import json

import pytest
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
    EXPOSED_HEADERS,
    HSTS_HEADER,
    SECURITY_HEADERS,
    SecurityHeadersMiddleware,
    cors_middleware,
)
from eulen.services.pagination import NEXT_CURSOR_HEADER
from tests.conftest import REPOSITORY_ROOT


def bare(*, origins: tuple[str, ...] = (), origin_regex: str | None = None) -> TestClient:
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
    cors_middleware(app, origins, origin_regex=origin_regex)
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
    client = bare(origins=("https://app.eulen.ai",))

    allowed = client.options(
        "/thing",
        headers={
            "Origin": "https://app.eulen.ai",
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

    assert allowed.headers["access-control-allow-origin"] == "https://app.eulen.ai"
    assert "access-control-allow-origin" not in refused.headers


def test_a_browser_may_read_every_header_a_client_relies_on() -> None:
    """A cross-origin response shows a script only the headers it exposes. The correlation id is
    the reference a failure state quotes (§26.3), `Retry-After` is when a rate-limited client
    may come back (`errors.rate_limited`), and `Content-Language` is the language of the text a
    response resolved (`accounts.content_language`); without the first two exposed, the browser
    hides them, and the third is listed so the policy names every header a client reads.
    `Link` and `X-Next-Cursor` are a list's next page (BLK-8): hidden, every paged list ended at
    its first page in a browser."""
    response = bare(origins=("https://app.eulen.ai",)).get(
        "/thing", headers={"Origin": "https://app.eulen.ai"}
    )

    exposed = {
        name.strip().lower()
        for name in response.headers["access-control-expose-headers"].split(",")
    }
    assert exposed == {
        "x-correlation-id",
        "retry-after",
        "content-language",
        "link",
        NEXT_CURSOR_HEADER.lower(),
    }
    assert exposed == {name.lower() for name in EXPOSED_HEADERS}


def test_credentials_are_never_allowed() -> None:
    """Eulen authenticates with an `Authorization` header, never a cookie (§5.3).

    Turning credentials on would permit cookies this product does not use, and it is the
    one setting under which a misconfigured origin becomes a session-riding vulnerability.
    """
    response = bare(origins=("https://app.eulen.ai",)).options(
        "/thing",
        headers={
            "Origin": "https://app.eulen.ai",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert "access-control-allow-credentials" not in response.headers


def test_the_allowed_methods_are_the_ones_the_api_actually_offers() -> None:
    """A method list naming more than §26's surface offers would be a claim rather than a
    policy. `HEAD` is absent because no route answers one; that every method a `/v1` route
    accepts is here is asserted against the mounted routes (`test_authorization.py`)."""
    assert set(ALLOWED_METHODS) == {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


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
    response = bare(origins=("https://app.eulen.ai",)).options(
        "/thing",
        headers={
            "Origin": "https://app.eulen.ai",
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
        update={"cors_allowed_origins": ("https://app.eulen.ai",)}
    )
    app: FastAPI = create_app(settings)

    with TestClient(app) as client:
        response = client.options(
            "/health",
            headers={
                "Origin": "https://app.eulen.ai",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert response.headers["access-control-allow-origin"] == "https://app.eulen.ai"


# ------------------------------------------------- pull-request preview origins ---

PRODUCTION_ORIGINS: tuple[str, ...] = ("https://app.eulen.ai", "https://eulen.ai")
"""Production's `CORS_ALLOWED_ORIGINS`, as `OPERATIONS.md` §1 records it: the web app, and the
marketing site, whose pricing page reads `GET /v1/plans`."""

STAGING_ORIGINS: tuple[str, ...] = (
    "https://app.eulen.ai",
    "https://app-staging.eulen.ai",
    "https://eulen.ai",
    "https://staging.eulen.ai",
)
"""Staging's `CORS_ALLOWED_ORIGINS`, as `OPERATIONS.md` §1 records it: both clients' staging
origins, and their production ones beside them."""

STAGING_ORIGIN_PATTERN = r"^https://(web|site)-eulen-frontend-pr-[1-9][0-9]{0,3}\.up\.railway\.app$"
"""Staging's `CORS_ALLOWED_ORIGIN_REGEX`, as `OPERATIONS.md` §1 records it: the `web` (app) and
`site` (marketing) services of the `eulen-frontend` repository's pull-request environments,
which the platform names `<repository>-pr-<number>` and serves at
`<service>-<environment>.up.railway.app`."""

PREVIEW_ORIGIN = "https://web-eulen-frontend-pr-24.up.railway.app"
SITE_PREVIEW_ORIGIN = "https://site-eulen-frontend-pr-24.up.railway.app"

LOOKALIKE_ORIGINS: tuple[str, ...] = (
    # Somebody else's hostname on the same platform domain.
    "https://evil-eulen.up.railway.app",
    "https://web-eulen-frontend.up.railway.app",
    # The platform domain as a prefix of a domain somebody else registers.
    "https://web-eulen-frontend-pr-24.up.railway.app.evil.com",
    "https://web-eulen-frontend-pr-24.up.railway.appevil.com",
    # A subdomain above the preview's own hostname.
    "https://x.web-eulen-frontend-pr-24.up.railway.app",
    # An unescaped dot would admit any character here.
    "https://web-eulen-frontend-pr-24Xup.railway.app",
    "https://web-eulen-frontend-pr-24.upXrailway.app",
    # Another service in the same preview, or another repository's previews.
    "https://api-eulen-frontend-pr-24.up.railway.app",
    "https://web-eulen-backend-pr-24.up.railway.app",
    "https://site-eulen-backend-pr-24.up.railway.app",
    # The two service names are an exact alternative, not a prefix, a suffix or a mixture.
    "https://websit-eulen-frontend-pr-24.up.railway.app",
    "https://website-eulen-frontend-pr-24.up.railway.app",
    "https://xsite-eulen-frontend-pr-24.up.railway.app",
    "https://sitex-eulen-frontend-pr-24.up.railway.app",
    "https://web|site-eulen-frontend-pr-24.up.railway.app",
    "https://-eulen-frontend-pr-24.up.railway.app",
    "https://site.eulen-frontend-pr-24.up.railway.app",
    "https://site-eulen-frontend-pr-24.up.railway.app.evil.com",
    "http://site-eulen-frontend-pr-24.up.railway.app",
    "https://site-eulen-frontend-pr-0.up.railway.app",
    # Not a pull-request number.
    "https://web-eulen-frontend-pr-0.up.railway.app",
    "https://web-eulen-frontend-pr-024.up.railway.app",
    "https://web-eulen-frontend-pr-12345.up.railway.app",
    "https://web-eulen-frontend-pr-24-a1b2.up.railway.app",
    "https://web-eulen-frontend-pr-.up.railway.app",
    # The right host, but not the origin a browser sends for it.
    "http://web-eulen-frontend-pr-24.up.railway.app",
    "https://web-eulen-frontend-pr-24.up.railway.app:8443",
    "https://web-eulen-frontend-pr-24.up.railway.app/",
    "https://web-eulen-frontend-pr-24.up.railway.app\n",
    "null",
)


def preflight(client: TestClient, origin: str) -> tuple[int, str | None]:
    """The status and `Access-Control-Allow-Origin` a browser's preflight from `origin` gets."""
    response = client.options(
        "/thing",
        headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
    )
    return response.status_code, response.headers.get("access-control-allow-origin")


def test_the_staging_pattern_admits_a_preview_and_nothing_that_merely_resembles_one() -> None:
    """The pattern is exact even though CORS does not guard student data here (bearer tokens,
    no credentials): a lookalike hostname is one somebody else can register."""
    client = bare(origins=STAGING_ORIGINS, origin_regex=STAGING_ORIGIN_PATTERN)

    for service in ("web", "site"):
        for number in ("1", "24", "9999"):
            origin = f"https://{service}-eulen-frontend-pr-{number}.up.railway.app"
            assert preflight(client, origin) == (200, origin)
    for origin in LOOKALIKE_ORIGINS:
        assert preflight(client, origin) == (400, None), origin


def test_the_staging_pattern_satisfies_the_settings_it_is_loaded_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read from the environment exactly as staging sets it: a raw string, not JSON."""
    monkeypatch.setenv("CORS_ALLOWED_ORIGIN_REGEX", STAGING_ORIGIN_PATTERN)

    settings = load_settings(Environment.LOCAL)

    assert settings.cors_allowed_origin_regex == STAGING_ORIGIN_PATTERN


def test_the_exact_origins_still_apply_beside_the_pattern() -> None:
    """The pattern is added to the list, never in place of it."""
    client = bare(origins=STAGING_ORIGINS, origin_regex=STAGING_ORIGIN_PATTERN)

    for origin in STAGING_ORIGINS:
        assert preflight(client, origin) == (200, origin)
    simple = client.get("/thing", headers={"Origin": PREVIEW_ORIGIN})
    assert simple.headers["access-control-allow-origin"] == PREVIEW_ORIGIN


def test_production_admits_its_two_origins_and_no_preview() -> None:
    """Production sets `CORS_ALLOWED_ORIGINS` to the app and the site, and no pattern."""
    client = bare(origins=PRODUCTION_ORIGINS)

    for origin in PRODUCTION_ORIGINS:
        assert preflight(client, origin) == (200, origin)
    for origin in (
        "https://app-staging.eulen.ai",
        "https://staging.eulen.ai",
        "https://www.eulen.ai",
        PREVIEW_ORIGIN,
        SITE_PREVIEW_ORIGIN,
    ):
        assert preflight(client, origin) == (400, None), origin


def test_the_marketing_origin_can_read_the_public_plans_under_production_origins() -> None:
    """The pricing page's request, end to end through `create_app`: a `GET` with no credential,
    whose preflight a browser sends only if the page adds a non-safelisted header — so both the
    preflight and the simple request's `Access-Control-Allow-Origin` are proved."""
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"cors_allowed_origins": PRODUCTION_ORIGINS}
    )

    with TestClient(create_app(settings)) as client:
        response = client.options(
            "/v1/plans",
            headers={
                "Origin": "https://eulen.ai",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "accept-language",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://eulen.ai"
    assert "GET" in response.headers["access-control-allow-methods"]
    assert "access-control-allow-credentials" not in response.headers


def test_a_pattern_alone_is_enough_to_register_the_middleware() -> None:
    assert preflight(bare(origin_regex=STAGING_ORIGIN_PATTERN), PREVIEW_ORIGIN) == (
        200,
        PREVIEW_ORIGIN,
    )


def test_no_profile_sets_a_pattern_by_default() -> None:
    """Production's pattern stays unset unless an environment sets one; only staging does."""
    for environment in (Environment.LOCAL, Environment.TEST):
        assert load_settings(environment).cors_allowed_origin_regex is None
    assert AppSettings.model_fields["cors_allowed_origin_regex"].default is None


def test_a_configured_pattern_reaches_the_application() -> None:
    """The wiring, end to end, through `create_app`."""
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"cors_allowed_origin_regex": STAGING_ORIGIN_PATTERN}
    )

    with TestClient(create_app(settings)) as client:
        response = client.options(
            "/health",
            headers={"Origin": PREVIEW_ORIGIN, "Access-Control-Request-Method": "GET"},
        )

    assert response.headers["access-control-allow-origin"] == PREVIEW_ORIGIN


def test_the_runbook_records_the_values_these_tests_prove() -> None:
    """An operator copies these from `OPERATIONS.md`, so the runbook carries exactly the values
    tested here, and production is recorded with no pattern."""
    runbook = (REPOSITORY_ROOT / "OPERATIONS.md").read_text(encoding="utf-8")

    assert f"`{STAGING_ORIGIN_PATTERN}`" in runbook
    assert "`" + json.dumps(list(STAGING_ORIGINS)) + "`" in runbook
    assert "`" + json.dumps(list(PRODUCTION_ORIGINS)) + "`" in runbook
