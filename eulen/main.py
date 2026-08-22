"""The `api` process: the FastAPI application (§30.1).

`create_app()` is a factory, and there is deliberately **no module-level `app`**. uvicorn
serves it with `--factory` (see the `Procfile`). Two reasons, both concrete: a
module-level instance would configure logging and initialise Sentry as an import side
effect, so merely importing this module from a test or a script would reconfigure the
process; and the test suite needs applications built against a chosen settings profile,
which a singleton constructed at import time cannot provide.

**Observability is configured before the application object exists.** Anything built
afterwards — a route, a middleware, a dependency, a third-party library initialising
itself — emits through the structured, redacted handler from its first line rather than
through Python's default one (§25.1, §21.7).

Route registration is deliberately thin here. §26's `/v1` surface arrives one phase at a
time and each phase mounts its own router; the health routes sit outside `/v1` because
they are platform probes rather than product API.

**The authorization boundary is assembled here, once per process** (§5.3). The identity
provider, the Turnstile verifier and the rate limiter are built in the lifespan and
handed to the accounts package as one runtime object, so a request-scoped dependency
never rebuilds a JWKS cache, a Redis script or an HTTP connection pool. Deny-by-default
is a property of the routes themselves rather than of a middleware: every route outside
`PUBLIC_PATHS` declares the dependency, and a test walks this application's real route
table to prove it.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta

import httpx2
from fastapi import FastAPI

from config import get_settings
from config.base import AppSettings
from eulen.accounts import router as session_router
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.errors import ApiError, handle_api_error
from eulen.accounts.identity import LAUNCH_PROVIDER, OidcIdentityProvider
from eulen.data import Database, ObjectStorage, RedisConnection, register_dependencies
from eulen.observability import CorrelationIdMiddleware, configure_observability
from eulen.observability.router import router as health_router
from eulen.security import CorrelationThresholds, RateLimiter, TurnstileVerifier

logger = logging.getLogger(__name__)

API_TITLE = "Eulen"
API_VERSION = "1"
"""The API's version, not the build's. §26.1 versions the surface as `/v1`; a build
identifier belongs in `SENTRY_RELEASE`, where it can change without implying that the
contract did."""


def _build_lifespan(
    settings: AppSettings,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """Build the lifespan that owns this process's persistence clients (§4).

    The three clients are created once per process and disposed on shutdown, and they
    are the same objects `/health/ready` probes — a probe against a connection nobody
    else uses would answer a question nobody asked (§25.5).

    Construction opens no sockets. All three connect lazily, which is what lets an
    instance start, serve `/health`, and report an unreachable dependency as `failing`
    rather than failing to start beside it. In production a *missing* dependency is
    already impossible by then: `config/production.py` narrows the required variables,
    so the process exits during settings construction rather than reaching here.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        database = Database(settings)
        redis = RedisConnection(settings)
        storage = ObjectStorage(settings)
        register_dependencies(settings, database, redis, storage)

        http = httpx2.AsyncClient()
        setattr(app.state, STATE_ATTRIBUTE, build_accounts_runtime(settings, database, redis, http))

        app.state.database = database
        app.state.redis = redis
        app.state.storage = storage
        app.state.http = http
        try:
            yield
        finally:
            await http.aclose()
            await database.dispose()
            await redis.close()

    return lifespan


def build_accounts_runtime(
    settings: AppSettings,
    database: Database,
    redis: RedisConnection,
    http: httpx2.AsyncClient,
) -> AccountsRuntime:
    """Assemble §5.3's authorization boundary from the settings surface.

    One place where the launch identity provider is named, and it is named as *data* --
    `LAUNCH_PROVIDER` is the string recorded in `user_identities`, and the three OIDC
    coordinates beside it are ordinary configuration. Moving to a different provider is
    those three values plus a backfill (§32.4, §32.67); nothing in this function is
    vendor-shaped, and nothing outside the `accounts` package sees any of it.
    """
    return AccountsRuntime(
        database=database,
        identity=OidcIdentityProvider(
            http,
            provider=LAUNCH_PROVIDER,
            issuer=settings.identity_issuer,
            jwks_url=settings.identity_jwks_url,
            audience=settings.identity_audience,
            cache_seconds=settings.identity_jwks_cache_seconds,
        ),
        turnstile=TurnstileVerifier(http, settings.turnstile_secret_key),
        limiter=RateLimiter(redis),
        thresholds=CorrelationThresholds(
            window=timedelta(hours=settings.abuse_correlation_window_hours),
            device_challenge=settings.abuse_device_account_threshold,
            device_block=settings.abuse_device_account_block_threshold,
            asn_challenge=settings.abuse_asn_account_threshold,
            asn_block=settings.abuse_asn_account_block_threshold,
        ),
        rate_limit_per_minute=settings.rate_limit_per_user_per_minute,
    )


def create_app(settings: AppSettings | None = None) -> FastAPI:
    """Build the application. Pass `settings` to build against a specific profile."""
    resolved = settings if settings is not None else get_settings()
    configure_observability(resolved)

    app = FastAPI(
        title=API_TITLE,
        version=API_VERSION,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
        lifespan=_build_lifespan(resolved),
    )
    app.add_middleware(CorrelationIdMiddleware)
    app.add_exception_handler(ApiError, handle_api_error)
    app.include_router(health_router)
    app.include_router(session_router)

    logger.info(
        "Application configured",
        extra={
            "eulen_environment": resolved.environment.value,
            "eulen_service_role": resolved.service_role.value,
        },
    )
    return app
