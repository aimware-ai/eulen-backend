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

Route registration is not done here at all. Each block declares its routers in its manifest
and `eulen/registry.py` lists the blocks, so this module mounts whatever the registry holds, in
its order, once `eulen.blocks.require_available` has proven every enabled block can run in this
image (`EULEN_MODULAR_MONOLITH.md` §5); the health routes sit outside `/v1` because they are
platform probes rather than product API.

**The authorization boundary is assembled here, once per process** (§5.3). The identity
provider, the Turnstile verifier, the rate limiter and the credit engine are built in the
lifespan and handed to the accounts package as one runtime object, so a request-scoped
dependency never rebuilds a JWKS cache, a Redis script or an HTTP connection pool.
Deny-by-default is a property of the routes themselves rather than of a middleware: every
route outside `PUBLIC_PATHS` declares the dependency, and a test walks this application's
real route table to prove it.

**The inference runtime is assembled after metering, and that ordering is load-bearing**
(§0.3). Nothing may call the provider on an unmetered path, so the credit service is built
first and handed in — `MeteredInference` is the only object with a provider client, and
nothing outside the inference package can reach past it to an unmetered one.

**The billing runtime is a second object, and the split is the package boundary** (§19.2).
`billing` depends on `accounts` and never the reverse, so the Stripe gateway lives in its
own runtime and reaches the capabilities endpoint through the `PlanSource` protocol rather
than through an import. Assembling both here is the one place that knows about both.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from typing import Any

import httpx2
from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.errors import ServerErrorMiddleware

from config import get_settings
from config.base import AppSettings, Environment
from eulen.accounts import pictures as account_pictures
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.errors import (
    ApiError,
    cost_ceiling_reached,
    free_allowance_exhausted,
    handle_api_error,
    provider_unavailable,
)
from eulen.accounts.events.streams import build_streams, register_streams
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.identity import LAUNCH_PROVIDER, OidcIdentityProvider
from eulen.accounts.openapi import described
from eulen.accounts.pictures import register_provider_picture_ingest
from eulen.accounts.send_email_hook import STATE_ATTRIBUTE as ACCOUNT_EMAIL_STATE_ATTRIBUTE
from eulen.accounts.send_email_hook import AccountEmailHook
from eulen.accounts.service import compose_departures, register_departure
from eulen.agent import pictures as provider_pictures
from eulen.agent import study_groups
from eulen.agent.presence import PresenceService
from eulen.agent.queries import AgentQueries
from eulen.agent.runtime import STATE_ATTRIBUTE as AGENT_STATE_ATTRIBUTE
from eulen.agent.runtime import build_agent_runtime
from eulen.analytics.manifest import MANIFEST as ANALYTICS
from eulen.analytics.runtime import STATE_ATTRIBUTE as ANALYTICS_STATE_ATTRIBUTE
from eulen.analytics.runtime import build_analytics_runtime
from eulen.billing import departures as billing_departures
from eulen.billing.catalogue import PlanCatalogue
from eulen.billing.factories import build_gateway, build_overage_rate
from eulen.billing.runtime import STATE_ATTRIBUTE as BILLING_STATE_ATTRIBUTE
from eulen.billing.runtime import BillingRuntime
from eulen.billing.service import EventProcessor
from eulen.blocks import assess_extensions, mounted_routes, require_available
from eulen.chat.agent_reads import register_agent_reads
from eulen.chat.attachment_references import register_attachment_references
from eulen.chat.runtime import STATE_ATTRIBUTE as CHAT_STATE_ATTRIBUTE
from eulen.chat.runtime import build_chat_runtime
from eulen.chat.streaming import GenerationStream, NotificationStream
from eulen.data import register_dependencies
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import RedisConnection, queue_client
from eulen.inference.client import (
    CostCeilingReachedError,
    FreeAllowanceSpentError,
    InferenceError,
    failure_facts,
    failure_of,
)
from eulen.inference.runtime import STATE_ATTRIBUTE as INFERENCE_STATE_ATTRIBUTE
from eulen.inference.runtime import (
    build_inference_runtime,
    register_inference_dependency,
)
from eulen.kit import envelopes as kit_envelopes
from eulen.kit import openapi as kit_openapi
from eulen.knowledge.ingestion.runtime import build_ingestion_runtime
from eulen.knowledge.runtime import STATE_ATTRIBUTE as KNOWLEDGE_STATE_ATTRIBUTE
from eulen.knowledge.runtime import build_knowledge_runtime
from eulen.memory.runtime import STATE_ATTRIBUTE as MEMORY_STATE_ATTRIBUTE
from eulen.memory.runtime import MemoryRuntime
from eulen.observability import configure_observability
from eulen.observability.middleware import CorrelationIdMiddleware
from eulen.registry import MANIFESTS
from eulen.retention import announcements
from eulen.retention.runtime import STATE_ATTRIBUTE as RETENTION_STATE_ATTRIBUTE
from eulen.retention.runtime import build_retention_runtime
from eulen.security.abuse import CorrelationThresholds
from eulen.security.body_limit import BodyLimitMiddleware
from eulen.security.headers import (
    DOCUMENTATION_PATHS,
    SecurityHeadersMiddleware,
    cors_middleware,
)
from eulen.security.ratelimit import RateLimiter
from eulen.security.turnstile import TurnstileVerifier
from eulen.services.diagrams import PictureRenderer
from eulen.services.mail import build_mailer
from eulen.services.notifications import UnsubscribeLinks, build_notifier
from eulen.worker import MAX_TRIES, queue_of
from eulen.workspace.cards import DueCards, SharedCardSets
from eulen.workspace.chat_reads import ChatReads
from eulen.workspace.filed_work import FiledWork
from eulen.workspace.reference_export import StoredReferences
from eulen.workspace.reference_manager import connections as reference_connections
from eulen.workspace.runtime import STATE_ATTRIBUTE as WORKSPACE_STATE_ATTRIBUTE
from eulen.workspace.runtime import build_secret_box, build_workspace_runtime

logger = logging.getLogger(__name__)

API_TITLE = "Eulen"
API_VERSION = "1"
"""The API's version, not the build's. §26.1 versions the surface as `/v1`; a build
identifier belongs in `SENTRY_RELEASE`, where it can change without implying that the
contract did."""


class EulenAPI(FastAPI):
    """FastAPI, with the parts of its API description no route can declare for itself (§26.1)."""

    def openapi(self) -> dict[str, Any]:
        return kit_openapi.described(described(super().openapi()))


def _build_lifespan(
    settings: AppSettings, served: frozenset[str]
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

    **A disabled block's runtime is not built** (`EULEN_MODULAR_MONOLITH.md` §5.3). `served`
    names the blocks the startup check passed. Analytics is the one feature block a deployment
    can leave out: every other is needed by the kernel's own wiring, directly or through a block
    that is (`BlockManifest.needs`), so the startup check has already refused any deployment
    leaving one of them out.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        database = Database(settings)
        redis = RedisConnection(settings)
        storage = ObjectStorage(settings)
        register_dependencies(settings, database, redis, storage)

        # §21.4's honest identification, on the one client every outbound call shares. Without
        # it the client sends `python-httpx2`'s own default, which identifies Eulen as nobody —
        # the posture §21.4 names as the one that gets a crawler blocked wholesale. It is also
        # what lets the academic providers (OpenAlex, DOAJ, Crossref, PubMed, arXiv, Springer)
        # be reached through `build_academic_providers`, which hands each of them this client.
        http = httpx2.AsyncClient(headers={"User-Agent": settings.fetch_user_agent})
        gateway = build_gateway(settings, redis)
        stream = build_cost_ledger_stream(settings, http)
        engine = BucketEngine(redis)
        metering = CreditService(
            settings,
            engine,
            stream,
            database=database,
            # §18.7's block may only offer overage where overage can actually be bought.
            overage_purchasable=gateway.overage_price_id is not None and gateway.can_checkout,
        )

        setattr(
            app.state,
            STATE_ATTRIBUTE,
            build_accounts_runtime(
                settings, database, redis, http, metering, PlanCatalogue(gateway), storage
            ),
        )

        # The mailer, built here rather than beside the notifier below because the identity
        # provider's send-email hook needs it too (§32.115): the account emails go through the same
        # integration as every other email, handed to the kernel through the port it declares
        # (`AccountMailer`, D3(a)), so the kernel never imports the tier that implements it.
        mailer = build_mailer(settings, http)
        account_email = AccountEmailHook(
            secrets=settings.account_email_hook_secrets,
            client_origin=settings.client_origin,
            mailer=mailer,
            database=database,
            redis=redis,
        )
        setattr(app.state, ACCOUNT_EMAIL_STATE_ATTRIBUTE, account_email)

        # §9 and §20, built after metering because nothing calls the provider except
        # through it (§0.3). The readiness registration is what makes `/health/ready`
        # answer for provider reachability rather than reporting three dependencies and
        # staying quiet about the one that generates (§25.5).
        inference = build_inference_runtime(settings, database, redis, metering)
        register_inference_dependency(inference)
        setattr(app.state, INFERENCE_STATE_ATTRIBUTE, inference)

        # The queue every request hands its longer work to. `None` only without a `REDIS_URL`,
        # which production requires: work is then recorded and left for a sweep, or refused.
        queue = None if settings.redis_url is None else queue_client(settings)

        # §10, built before the conversation layer because a turn's first act after
        # admission is to classify and retrieve (§10.2, §10.1.1). Which sources exist and
        # whether each is available is decided here and nowhere else, which is what makes
        # §10.1.1's hierarchy configuration rather than control flow.
        knowledge = build_knowledge_runtime(settings, database, redis, metering, http)
        setattr(app.state, KNOWLEDGE_STATE_ATTRIBUTE, knowledge)

        # §10.3, built here because the API's only use of it is the accepted-type registry
        # (§7.6): which routes this image can serve decides what
        # `GET /v1/capabilities/attachments` publishes, and an `api` image with no
        # document-processing group installed publishes fewer types rather than offering ones
        # it cannot process (§32.44). The worker builds its own from the same factory.
        ingestion = build_ingestion_runtime(settings, http)

        # §7, §8 and §11, built after inference because every turn goes through the
        # metered path and nothing may reach the provider around it (§0.3). It is handed
        # the worker registry's own queue resolver, because a turn is dispatched to the
        # interactive worker from here (§7.9) and the registry is the one source of which
        # queue that is.
        chat = build_chat_runtime(
            settings,
            database,
            redis,
            inference,
            knowledge,
            ingestion,
            storage,
            queue,
            queue_of,
            workspace=ChatReads(),
        )
        setattr(app.state, CHAT_STATE_ATTRIBUTE, chat)
        # §11.4's embedding dispatch is `chat`'s job on `chat`'s queue, and `memory` may not
        # reach up for either (`EULEN_MODULAR_MONOLITH.md` B7), so the one place that knows
        # both blocks hands the panel a callable. A deployment with no broker or no embedding
        # model degrades inside it: the fact stays rankable on its other two arms (§11.6).
        setattr(
            app.state,
            MEMORY_STATE_ATTRIBUTE,
            MemoryRuntime(dispatch_embedding=chat.dispatch_embedding),
        )
        setattr(
            app.state,
            BILLING_STATE_ATTRIBUTE,
            BillingRuntime(
                gateway=gateway,
                processor=EventProcessor(gateway, build_overage_rate(settings), metering.movements),
                queue=queue,
                queue_of=queue_of,
            ),
        )

        # §17.4's deliverer, built before the agent runtime because Council and agent
        # tasks raise two of its categories (§17.4) and both need durable rows rather
        # than stream events a closed laptop deletes.
        notifier = build_notifier(
            database,
            NotificationStream(redis),
            mailer,
            client_origin=settings.client_origin,
            unsubscribe=UnsubscribeLinks.from_settings(settings),
        )

        # §16.6: who is online, away, busy or offline. Built before the departure below, which
        # tells everyone who could see a deleted account that it is gone — and reads who that is
        # before the study-group departure after it takes the account out of its groups.
        presence = PresenceService(
            database, redis, away_after=timedelta(seconds=settings.presence_away_after_seconds)
        )

        # §4.6 and §16.5: deleting an account leaves its study groups, and `accounts`
        # cannot import the package that owns them, so the departure is registered here,
        # where both exist. Registered with the process's own database and the chat layer's
        # activity stream, which is what tells a thread's watchers its queue changed.
        #
        # A student who deletes their account has not left their Zotero key with us either:
        # their reference-manager connections go in the same transaction, and the vendor is
        # asked to end the grant after it commits (`reference_manager/connections.departure`).
        # And the announcements it closed are forgotten with it (D28, `announcements.departure`).
        #
        # §16.6: a deleted account's pictures go with it — the rows in the deletion's transaction,
        # the objects after it — and its presence ends, told to everyone who could see it.
        #
        # And a deleted account is charged nothing more: its seat-fallback consent is withdrawn in
        # the transaction, and Stripe is asked after it to end its own plan at the period end,
        # which the departure sweep asks again until Stripe has confirmed (`billing.departures`).
        register_departure(
            compose_departures(
                billing_departures.departure(database, gateway),
                presence.departure(),
                account_pictures.departure(storage),
                study_groups.departure(database, chat.activity),
                reference_connections.departure(
                    build_secret_box(settings),
                    http,
                    reference_connections.VendorApplication(
                        zotero_client_id=settings.zotero_client_id,
                        zotero_client_secret=settings.zotero_client_secret,
                    ),
                ),
                announcements.departure,
            )
        )

        # §12–§16.5, built after chat because Deep Research writes into a thread the
        # same way an ordinary turn does, and shares its reattachment mechanism (§7.5).
        setattr(
            app.state,
            AGENT_STATE_ATTRIBUTE,
            build_agent_runtime(
                settings,
                database,
                inference,
                knowledge,
                GenerationStream(redis),
                NotificationStream(redis),
                notifier,
                chat.activity,
                queue,
                queue_of=queue_of,
                hub=chat.hub,
                max_tries=MAX_TRIES,
                presence=presence,
                storage=storage,
                card_sets=SharedCardSets(),
            ),
        )

        # §16.1–§16.4, built last because it shares the inference client's embedder and
        # the ingestion pipeline every earlier runtime already assembled (§0.3's ordering
        # applied to a layer with no model call of its own).
        workspace = build_workspace_runtime(
            settings,
            database,
            storage,
            inference,
            ingestion,
            redis,
            queue,
            queue_of,
            metering,
            http,
            # §16.4.1: every diagram a client shows is a picture drawn here, in the diagram
            # browser the export workers draw in, with the same timeout.
            PictureRenderer(
                browser_url=settings.diagram_render_browser_url,
                timeout_seconds=settings.diagram_render_timeout_seconds,
            ),
            knowledge,
        )
        setattr(app.state, WORKSPACE_STATE_ATTRIBUTE, workspace)

        # §17, built after metering because the usage widget reads **live** bucket state
        # (§17.1, §32.23) — through the same `CreditService` a turn is admitted against,
        # so the Dashboard and the block can never disagree about what is left.
        setattr(
            app.state,
            RETENTION_STATE_ATTRIBUTE,
            # The Dashboard's cards due and the work filed under each course are `workspace`'s,
            # asked through the ports `retention` declares (`retention.dashboard.DueCards`,
            # `retention.activity.FiledWork`).
            build_retention_runtime(database, metering, notifier, DueCards(), FiledWork()),
        )

        # §23 and §25.4. `register_streams` is what connects §4.5's retrieval-telemetry sink to
        # the write path that produces it: a request handler, a worker job and a scheduled sweep
        # reach it through three different runtimes, so the sink is a process-level registration
        # rather than a nullable parameter on every retrieval path (`accounts/events/streams.py`).
        streams = build_streams(settings, http)
        register_streams(streams)

        # §17. `agent` owns the task, group and skill rows the Dashboard, the recap, the
        # exports and a turn's skill catalogue ask for, and every one of those callers is
        # kept out of `agent` by the layer contract, so the reads are registered here
        # rather than imported there (`chat/agent_reads.py`).
        register_agent_reads(AgentQueries())
        # §16.4. An attached paper's reference list is `workspace`'s export, and the attachment
        # route that serves it is `chat`'s, beneath `workspace`: the route asks through the port
        # it declares, filled here (`chat/attachment_references.py`).
        register_attachment_references(StoredReferences())
        if ANALYTICS.name in served:
            setattr(
                app.state,
                ANALYTICS_STATE_ATTRIBUTE,
                build_analytics_runtime(
                    settings,
                    database,
                    storage,
                    queue,
                    queue_of,
                    RateLimiter(redis),
                ),
            )

        # D5 for the extensions this process built (§5.3): each implementation's own answer, in
        # one line, and production stops here without one it cannot honestly run without.
        assess_extensions(
            (block for block in MANIFESTS if block.name in served),
            (knowledge, ingestion, mailer, account_email, workspace, workspace.pictures),
            settings,
        )

        # §16.6: a provider's picture is fetched by the worker, through the block that holds the
        # SSRF guard; the kernel, which notices a new picture address on a verified token, asks
        # through the port it declares. Without a queue there is nothing to ask, and the address is
        # offered again on the next request.
        if queue is not None:
            register_provider_picture_ingest(provider_pictures.enqueuer(queue, queue_of))
        presence.start()

        app.state.database = database
        app.state.redis = redis
        app.state.storage = storage
        app.state.http = http
        try:
            yield
        finally:
            # Unregistered before the HTTP client it holds is closed, so nothing can
            # append to a stream over a client that is going away.
            register_streams(None)
            register_departure(None)
            register_provider_picture_ingest(None)
            register_agent_reads(None)
            register_attachment_references(None)
            await presence.close()
            await chat.hub.close()
            await workspace.pictures.close()
            await knowledge.close()
            if queue is not None:
                await queue.aclose()
            await inference.metered.client.aclose()
            await inference.gateway.aclose()
            await http.aclose()
            await database.dispose()
            await redis.close()

    return lifespan


def build_accounts_runtime(
    settings: AppSettings,
    database: Database,
    redis: RedisConnection,
    http: httpx2.AsyncClient,
    metering: CreditService,
    plans: PlanCatalogue | None = None,
    storage: ObjectStorage | None = None,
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
        credits=metering,
        settings=settings,
        plans=plans,
        storage=storage,
    )


async def handle_inference_error(request: Request, exc: Exception) -> JSONResponse:
    """A model call that failed inside a request, answered as §20.5 says: honestly, with nothing
    charged, and as something to try again unless what stopped it is the student's own limit.

    A streamed turn writes its failure to its stream (`eulen/chat/turn.py`). This is for the routes
    that wait for a model's answer: a draft, feedback, flashcards.
    """
    if not isinstance(exc, InferenceError):  # pragma: no cover — registered for these only
        raise exc
    code, cause = failure_of(exc)
    logger.warning(
        "A model call failed inside a request",
        extra={"error_code": code.value, "failure_cause": cause.value} | failure_facts(exc),
    )
    if isinstance(exc, FreeAllowanceSpentError):
        refusal = free_allowance_exhausted()
    elif isinstance(exc, CostCeilingReachedError):
        refusal = cost_ceiling_reached(reset_at=None)
    else:
        refusal = provider_unavailable()
    return await handle_api_error(request, refusal)


async def handle_validation_error(_request: Request, exc: Exception) -> JSONResponse:
    """FastAPI's own `422`, without the values it refused (`accounts.openapi` describes it).

    A refused value is whatever the client sent: as large as the body, or something a response
    cannot carry back at all, such as `NaN` or half of an emoji, which made the refusal a `500`.
    """
    if not isinstance(exc, RequestValidationError):  # pragma: no cover — registered for this only
        raise exc
    problems = [
        {name: value for name, value in problem.items() if name != "input"}
        for problem in exc.errors()
    ]
    return JSONResponse(
        {"detail": jsonable_encoder(problems)}, status.HTTP_422_UNPROCESSABLE_CONTENT
    )


def create_app(settings: AppSettings | None = None) -> FastAPI:
    """Build the application. Pass `settings` to build against a specific profile."""
    resolved = settings if settings is not None else get_settings()
    configure_observability(resolved)

    # The schema and its Swagger page are for the people who build this backend, and a
    # deployment serves neither. FastAPI writes the document from the route docstrings, which
    # name modules, files and design sections, and §26.3 lets no endpoint disclose internal
    # mechanics. The document is still generated on demand (`app.openapi()`), which is what
    # the tests and the wheel check in CI read.
    documented = resolved.environment is not Environment.PRODUCTION
    # The startup check runs before anything is built, so a block configuration enables but this
    # image cannot run, or a block that needs one configuration left out, stops the process here
    # rather than on its first request (§5.3).
    blocks = require_available(MANIFESTS, resolved)
    app = EulenAPI(
        title=API_TITLE,
        version=API_VERSION,
        docs_url="/docs" if documented else None,
        redoc_url=None,
        openapi_url="/openapi.json" if documented else None,
        lifespan=_build_lifespan(resolved, frozenset(block.name for block in blocks)),
    )
    # §21.7's transport hardening. Order matters and is the reverse of what it reads like:
    # Starlette applies middleware outermost-first in *reverse* registration order, so CORS
    # is registered last and therefore runs first — a preflight is answered before anything
    # else touches the request, and the security headers are applied to whatever comes
    # back, including a CORS rejection. The body bound is registered first and therefore
    # runs last, just outside the routes: the `413` it writes still passes back through the
    # correlation id, the security headers and CORS, exactly like any other answer. So does the
    # `500` for a failure nothing handled, which is why it is written here: Starlette's own is
    # outside all of these, and a browser cannot read an answer CORS never touched.
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(ServerErrorMiddleware)
    kit_envelopes.install(app)
    app.add_middleware(CorrelationIdMiddleware)
    app.add_middleware(
        SecurityHeadersMiddleware,
        documentation_paths=DOCUMENTATION_PATHS if documented else frozenset(),
    )
    cors_middleware(
        app,
        resolved.cors_allowed_origins,
        origin_regex=resolved.cors_allowed_origin_regex,
    )
    app.add_exception_handler(ApiError, handle_api_error)
    app.add_exception_handler(InferenceError, handle_inference_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    # Every enabled block's routers, the kernel's first (`eulen/registry.py`): the published ones,
    # then the machine-only ones outside `/v1` and the schema, authenticated by signed request
    # rather than bearer token (§19.6).
    for router in mounted_routes(blocks):
        app.include_router(router)

    logger.info(
        "Application configured",
        extra={
            "eulen_environment": resolved.environment.value,
            "eulen_service_role": resolved.service_role.value,
        },
    )
    return app
