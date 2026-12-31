"""Assembling the retrieval layer once per process (§10.1.1, §10.2, §10.5, §10.7–§10.10,
§32.44, §32.71).

**This module is the configuration §10.1.1 requires the hierarchy to be.** Which sources
exist, at which priority, and whether each is available is decided here and nowhere else —
so adding a rung when a contract lands is a `register` call, and removing one when it
lapses is deleting that call. Nothing in `retrieval.py` names a source, and nothing in
`library.py` knows where it sits in the order.

**Phase 8 replaced three `UnavailableSource` registrations with real rungs, and nothing else
changed.** That is what the placeholder was for: the descent, the telemetry, the capability
states and the honesty copy are all exactly as Phase 7 left them, because a rung that reports
unavailable and a rung that reports `empty` were always the same shape to the code that walks
them. The three are now `AcademicSource` (§10.7), `PaperPassageSource` (§10.9) and
`WebSearchSource` (§10.9), and each still answers `available()` honestly from its own
configuration.

**Everything is built here rather than per turn.** The reranker holds a loaded
cross-encoder, the router holds a Redis-backed cache, each source holds a database, and the
external rungs hold HTTP clients. Rebuilding any of them per turn would put a model load or
a connection on the busiest path in the product.

**Configuration is not availability** (§32.44). An unconfigured reranker produces a real
stage that does not rerank; an unset Springer key produces a provider that reports
unavailable inside a rung that is still available through five others; an unset Firecrawl key
produces a fetch ladder that stops at rung 1 and a paper-passages rung that is skipped and
recorded. None of those is a disabled retrieval layer, and none is reported as one.

**One `httpx2` client is shared by every academic provider and by Brave**, and Tavily gets
its own — see `websearch.py` for why that asymmetry is a credential-scoping requirement
rather than an inconsistency.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Final

import httpx2

from config.base import AppSettings
from eulen.accounts.credits import CreditService
from eulen.accounts.fuse import SpendFuse
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.accounts.pricing.catalog import ModelKind, UnpricedError, default_catalog
from eulen.accounts.pricing.routes import reranker_key
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from eulen.inference.client import CredentialReference
from eulen.inference.reasoning import reasoning_levels
from eulen.inference.runtime import GATEWAY_CREDENTIAL_ENTRY_POINT
from eulen.inference.visual_embedding import VisualEmbeddingClient
from eulen.knowledge import library, rerank
from eulen.knowledge.external import pacing, plans, websearch
from eulen.knowledge.external.academic import AcademicSource
from eulen.knowledge.external.boundary import assess
from eulen.knowledge.external.cache import WebCache
from eulen.knowledge.external.fetch import BrowserFetcher, FetchLadder, FetchPolicy
from eulen.knowledge.external.firecrawl import NAME as FIRECRAWL
from eulen.knowledge.external.firecrawl import FirecrawlClient
from eulen.knowledge.external.language import LanguageResolver
from eulen.knowledge.external.papers import PaperPassageSource
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.external.providers import AcademicProvider
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.core import CoreProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.datacite import NAME as DATACITE
from eulen.knowledge.external.providers.datacite import DataCiteProvider
from eulen.knowledge.external.providers.doaj import DoajProvider
from eulen.knowledge.external.providers.openalex import OpenAlexProvider
from eulen.knowledge.external.providers.pubmed import PubMedProvider
from eulen.knowledge.external.providers.semanticscholar import SemanticScholarProvider
from eulen.knowledge.external.providers.springer import SpringerProvider
from eulen.knowledge.external.reader import MarkupReader
from eulen.knowledge.external.throttle import HostThrottle
from eulen.knowledge.external.works import WorkFinder
from eulen.knowledge.models import VISUAL_EMBEDDING_DIMENSIONS
from eulen.knowledge.names import NamesWithheld
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.routing import Router
from eulen.knowledge.sources import DescentBudget, SourceRegistry

STATE_ATTRIBUTE: Final = "knowledge"
"""Where the runtime lives on `app.state`."""

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class KnowledgeRuntime:
    """The per-process retrieval collaborators."""

    router: Router
    registry: SourceRegistry
    reranker: Reranker
    top_k: int
    rung_ceiling: int
    descent_seconds: float
    crossref: CrossrefProvider
    """§32.40's retraction feed, held so the scheduled sweep can reach it without building a
    second Crossref client with a second contact address (§21.4's honest identification)."""

    openalex: OpenAlexProvider
    """The one OpenAlex provider the retrieval rung searches with, held so the sweep's
    verification asks about a flag through the same key, contact address and billed-call counter
    rather than a second instance that §33.1 item 9's measurement would not see."""

    firecrawl: FirecrawlClient
    """§10.9's hosted client, held for the same reason `crossref` is: the paper-passages rung,
    the fetch ladder's rung 2 and the monitoring task's configured-or-not answer all read the
    one client, and building a second would be a second connection pool to the same external
    service for no reason."""

    pacer: pacing.ProviderPacer
    """§32.73's gate, held so §32.40's sweep paces its walk through the same object the
    request path uses rather than through a second one with a second set of counters."""

    works: WorkFinder
    """What a DOI or a web address a student gives is, for a reference they add themselves (§16.1):
    the same registrants, pacing gate and fetch ladder as everything else here."""

    preprints: PreprintResolver
    """§22.4's record rung — what the registrants say each work is — held so both rungs that
    materialise external candidates and the Library's reference-manager import ask it through
    one object. It is the same pair of clients and the same pacing gate the rest of the
    retrieval layer uses, so a work's review status is decided one way wherever it is written."""

    ladder: FetchLadder
    """§32.43's fetch ladder, held so §14.3's recurring monitoring reads a student's page down
    the same path — the SSRF guard, the per-host throttle, the cheap rung first — that web search
    reads a discovered one down. A check used to call the hosted scraper directly, which was the
    one route from a URL a student typed to the network that skipped all three."""

    reader: MarkupReader
    """The child processes the ladder reads pages in (`reader.MarkupReader`), held so the process
    that built this runtime stops them when it shuts down (`close`)."""

    extension_checks: Mapping[str, Callable[[], bool]]
    """Each extension this layer holds (§3.3), and the implementation's own answer to whether it
    can run: a provider's `available()` less the deployment's disabled vendors, the web search
    rung's `available()` with its price, a fetch rung's `is_configured`, whether a reranker was
    built at all, and the visual embedder's `is_configured`. What `extension_states` reads."""

    def budget(self) -> DescentBudget:
        """A fresh budget for one turn (§10.1.1 requirement 2).

        Per turn rather than shared, because a budget carries a deadline and a shared one
        would mean the second turn in a process inherits the first turn's remaining time.
        """
        return DescentBudget(rung_ceiling=self.rung_ceiling, seconds=self.descent_seconds)

    def extension_states(self) -> dict[str, bool]:
        """Whether each extension this layer holds can run now (`EULEN_MODULAR_MONOLITH.md`
        §5.3), as each implementation answers it."""
        return {name: check() for name, check in self.extension_checks.items()}

    async def close(self) -> None:
        """Stop what this runtime started that outlives a request: the reader processes."""
        await self.reader.close()


def build_fetch_policy(settings: AppSettings) -> FetchPolicy:
    """§21.4's identification and bounds, as one object every rung shares.

    Shared rather than per rung, because §21.4's constraints are properties of *Eulen's
    fetching* rather than of any one transport — and a `User-Agent` that differed by rung
    would make Eulen several crawlers to an origin reading its own logs.
    """
    return FetchPolicy(
        user_agent=settings.fetch_user_agent,
        timeout_seconds=settings.fetch_timeout_seconds,
        max_bytes=settings.fetch_max_bytes,
        pdf_max_bytes=settings.fetch_pdf_max_bytes,
    )


def build_markup_reader(settings: AppSettings) -> MarkupReader:
    """The processes the fetch ladder reads pages in, sized and bounded by the settings."""
    return MarkupReader(
        processes=settings.fetch_read_processes,
        deadline_seconds=settings.fetch_read_deadline_seconds,
        # The pipeline `FetchLadder._judge` sends each page to, imported before a child is used.
        preload=(assess.__module__,),
    )


def build_host_throttle(settings: AppSettings, redis: RedisConnection) -> HostThrottle:
    """§21.4's per-host limiter, built from configuration in exactly one place.

    **One constructor rather than two, so §33.1's evaluation harness paces its fetches with
    the object the request path uses rather than with a copy of its arguments.** The harness
    exists to measure what ships; a harness that reassembled the throttle from the same
    settings but slightly differently would be measuring itself, and the difference would
    never announce itself.
    """
    return HostThrottle(
        redis,
        requests_per_minute=settings.fetch_host_requests_per_minute,
        penalty=timedelta(seconds=settings.fetch_host_penalty_seconds),
    )


def build_provider_pacer(
    redis: RedisConnection, fuse: SpendFuse, *, openalex_daily_calls: int | None = None
) -> pacing.ProviderPacer:
    """§32.73's gate, built in exactly one place.

    Same reasoning as `build_host_throttle`: §33.1's evaluation harness paces its own provider
    calls with the object the request path uses, from the same policy table, rather than from
    a copy of the numbers. A harness that paced itself differently from the product would be
    measuring a limit the product does not have.

    `openalex_daily_calls` overrides OpenAlex's allowance alone, because it is the one ceiling the
    retrieval plan's capacity turns on and money removes (`openalex_daily_search_calls`); every
    other row is the table's.
    """
    policies = dict(pacing.POLICIES)
    if openalex_daily_calls is not None:
        policies["openalex"] = replace(policies["openalex"], daily_calls=openalex_daily_calls)
    return pacing.ProviderPacer(redis, policies=policies, fuse=fuse)


def disabled_providers(settings: AppSettings) -> frozenset[str]:
    """§32.44's availability fact for outbound vendors, validated against §32.73's set.

    **A typo here would silently disable nothing**, which is precisely the failure mode §30.3
    refuses: a deployment that believed it had stopped calling a vendor would still be calling
    it, and nothing would say so. An unrecognised name is therefore a boot failure.
    """
    disabled = frozenset(settings.disabled_retrieval_providers)
    unknown = disabled - pacing.KNOWN_VENDORS
    if unknown:
        raise pacing.UnknownProviderError(min(unknown))
    return disabled


def enrichment_providers(settings: AppSettings) -> frozenset[str]:
    """The best-effort enrichment providers this deployment switched on, validated.

    The mirror image of `disabled_providers` and with the same rule: a name that is not an
    enrichment provider is a boot failure, because a deployment that believed it had switched one on
    would otherwise be running without it, and nothing would say so. A provider both named here and
    disabled is not asked — disabling is the stronger statement and is never overridden.
    """
    named = frozenset(settings.retrieval_enrichment_providers)
    unknown = named - {policy.provider for policy in plans.ENRICHMENT}
    if unknown:
        raise pacing.UnknownProviderError(min(unknown))
    return named - disabled_providers(settings)


def authenticated_providers(settings: AppSettings) -> frozenset[str]:
    """Which providers hold a credential this deployment configured.

    A fact about *this* deployment, read once at construction rather than per request, and
    passed to the pacing layer so a vendor's authenticated rate can apply where the vendor
    documents one. It is not a capability flag: `available()` still decides whether a provider
    may be called at all, and every provider here is callable without a key except the two that
    state otherwise.

    Read from settings rather than asked of each provider because the provider deliberately does
    not expose its credential — `openalex.py` and `springer.py` treat the key as an
    implementation detail, and a getter added only for pacing would be a getter that leaks a
    secret into anything that logs a provider.
    """
    authenticated: set[str] = set()
    if settings.openalex_api_key:
        authenticated.add("openalex")
    if settings.pubmed_api_key:
        authenticated.add("pubmed")
    if settings.springer_nature_api_key:
        authenticated.add("springer")
    if settings.core_api_key:
        authenticated.add("core")
    if settings.semantic_scholar_api_key:
        authenticated.add("semanticscholar")
    return frozenset(authenticated)


def build_academic_providers(
    settings: AppSettings, client: httpx2.AsyncClient
) -> tuple[AcademicProvider, ...]:
    """§10.7's source stack, in the order a reader should meet it.

    **The order decides nothing** — `AcademicSource` fans out concurrently and *fuses* — so
    this reads as an inventory rather than as a ranking. Every entry is free or free-tier;
    JSTOR is excluded outright by §10.7 and has no module. Semantic Scholar has one since a key
    was issued (C4 close-out), and keeps the rule that no ranking signal depends on it.

    **Every identified client carries the same contact address.** OpenAlex's polite pool,
    Crossref's polite pool and NCBI's required `email` are the same idea — §21.4's rule that an
    unattributable client is the one that gets rate-limited into uselessness — so they read one
    setting rather than three, and a deployment that sets it identifies Eulen to all of them at
    once. `crossref_contact_email` remains the name on the setting because that is the variable
    a deployed environment already sets; renaming it would be a configuration migration for no
    behaviour.
    """
    return (
        OpenAlexProvider(
            client,
            api_key=settings.openalex_api_key,
            mailto=settings.crossref_contact_email,
        ),
        DoajProvider(client),
        CrossrefProvider(client, contact_email=settings.crossref_contact_email),
        PubMedProvider(
            client,
            api_key=settings.pubmed_api_key,
            contact_email=settings.crossref_contact_email,
        ),
        ArxivProvider(client),
        SpringerProvider(client, api_key=settings.springer_nature_api_key),
        CoreProvider(client, api_key=settings.core_api_key),
        SemanticScholarProvider(client, api_key=settings.semantic_scholar_api_key),
    )


def build_knowledge_runtime(
    settings: AppSettings,
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    client: httpx2.AsyncClient,
) -> KnowledgeRuntime:
    """Assemble §10's retrieval layer from the settings surface.

    Rungs are registered in priority order for a human reader; the *order they are registered
    in* decides nothing, because `SourceRegistry.ordered` sorts by the priority each carries
    (§10.1.1).

    `metering` and `client` arrive from the caller rather than being built here: the credit
    service is the same one every other metered path uses (§0.3 — nothing reaches a provider
    except through it), and the HTTP client is the process's one shared pool (§27).
    """
    # §10.5's rerank stage, built once per process. The hosted route is the production path:
    # a multilingual cross-encoder on the request host's own CPU measured ~2.4 s per candidate
    # against an eight-second descent (`eval/launch/free_stack_rerank.json`), so the stage is
    # served by the model gateway, over its own credential — the same account the visual and
    # text embedders use. With no gateway, a configured model runs on the local CPU path and is
    # billed by nobody (`reranker_key` is then `None`). `rerank.build` returns `NoReranker` when
    # nothing is configured, so the absent case stays a real stage rather than a branch at each
    # call site (§32.44).
    rerank_key = reranker_key(settings)

    async def record_rerank(call: ModelCall) -> None:
        await metering.record_platform_call(
            purpose=ComputePurpose.RERANKING, call=call, at=datetime.now(UTC)
        )

    async def rerank_allowed() -> str | None:
        """Why the stage may not spend right now, or `None` when it may (§18.3, §32.44).

        A route Eulen pays per token for is gated on two things: a price it can charge
        against, and the spend fuse. The price is looked up per turn rather than trusted
        from startup — `readiness` already refuses a deployment that starts unpriced, so a
        lookup that fails here is a mid-process catalog change, not a configuration error.
        Either refusal keeps the produced order, and each names itself in the recorded
        outcome so a pricing gap cannot read as an account problem.
        """
        assert rerank_key is not None
        moment = datetime.now(UTC)
        try:
            price = default_catalog().model_price(rerank_key, moment)
        except UnpricedError:
            logger.error(
                "Reranker route is billed but has no price in force; the stage is degraded",
                extra={
                    "reranker_provider": rerank_key.provider,
                    "reranker_model": rerank_key.model,
                    "reranker_service_tier": rerank_key.service_tier,
                },
            )
            return "unpriced"
        if price.kind is not ModelKind.RERANKING:
            logger.error(
                "Reranker model is catalogued as another kind; the stage is degraded",
                extra={
                    "reranker_provider": rerank_key.provider,
                    "reranker_model": rerank_key.model,
                    "reranker_catalogued_as": price.kind.value,
                },
            )
            return "unpriced"
        if await metering.fuse.closed(metering.model_account(rerank_key.model), moment):
            return "account_unavailable"
        return None

    reranker = rerank.build(
        model=settings.retrieval_reranker_model,
        model_type=settings.retrieval_reranker_type,
        base_url=settings.model_gateway_base_url,
        credential=CredentialReference(
            entry_point=GATEWAY_CREDENTIAL_ENTRY_POINT,
            read=lambda: settings.model_gateway_api_key,
        ),
        timeout_seconds=settings.retrieval_reranker_timeout_seconds,
        max_retries=settings.retrieval_reranker_max_retries,
        hedge_seconds=settings.retrieval_reranker_hedge_seconds,
        http_client=client,
        record=record_rerank if rerank_key is not None else None,
        allowed=rerank_allowed if rerank_key is not None else None,
    )
    resolver = LanguageResolver(arabic_ratio=settings.arabic_verification_ratio)
    policy = build_fetch_policy(settings)
    pacer = build_provider_pacer(
        redis, metering.fuse, openalex_daily_calls=settings.openalex_daily_search_calls
    )
    disabled = disabled_providers(settings)
    # A vendor Eulen has no catalogued price for is never called on a student's behalf
    # (§18.3): without one the scraper is unconfigured, so the paper rung reports `absent`
    # and the fetch ladder stops beneath it, rather than spending on a cost nobody can charge.
    firecrawl = FirecrawlClient(
        (
            settings.firecrawl_api_key
            if metering.prices_vendor(Vendor.FIRECRAWL, datetime.now(UTC))
            else None
        ),
        timeout_seconds=settings.fetch_timeout_seconds,
        pdf_max_pages=settings.firecrawl_pdf_max_pages,
    )
    crossref = CrossrefProvider(client, contact_email=settings.crossref_contact_email)
    # §22.4's record rung, over the same client and the same pacing gate as everything above.
    # DataCite is keyless and free, which is what makes a registrant lookup affordable on a
    # student's request path rather than something that has to be deferred to a sweep (§10.7).
    datacite = DataCiteProvider(client)
    preprints = PreprintResolver(crossref=crossref, datacite=datacite, pacer=pacer)
    academic = build_academic_providers(settings, client)
    openalex = next(provider for provider in academic if isinstance(provider, OpenAlexProvider))
    searches = websearch.build_providers(settings, client=client, policy=policy)
    # §32.73: a vendor with no row in the policy table would be unpaced, which is the defect
    # that table exists to close. A provider added to this function without one therefore
    # fails at construction rather than being discovered by the vendor it overloaded.
    for vendor in (
        *[provider.name for provider in academic],
        *[search.name for search in searches],
        FIRECRAWL,
        DATACITE,
    ):
        pacer.policy(vendor)
    # §33.1 item 5's ranking signal, over the model gateway's credential, resolved per
    # request like every other provider call. Built unconditionally, exactly as `reranker` is: an
    # unconfigured visual_embedding_model makes `is_configured` false and
    # `VisualPageSource` degrade to the unwrapped hybrid ranking (§32.44), never an
    # exception a caller here has to branch on.
    visual_embedder = VisualEmbeddingClient(
        base_url=settings.model_gateway_base_url,
        model=settings.visual_embedding_model,
        credential=CredentialReference(
            entry_point=GATEWAY_CREDENTIAL_ENTRY_POINT,
            read=lambda: settings.model_gateway_api_key,
        ),
        dimensions=VISUAL_EMBEDDING_DIMENSIONS,
        timeout_seconds=settings.visual_embedding_request_timeout_seconds,
        max_retries=settings.visual_embedding_max_retries,
        image_long_side=settings.visual_embedding_image_long_side,
        jpeg_quality=settings.visual_embedding_jpeg_quality,
        page_text_characters=settings.visual_embedding_page_text_characters,
        http_client=client,
    )

    def corpus_rung(
        factory: Callable[..., library.CorpusSource],
    ) -> library.CorpusSource:
        """One internal rung, built from the settings both of them share.

        A local function rather than a dict of keyword arguments, because the two rungs
        take the same seven collaborators and `**kwargs` over a heterogeneous mapping is
        exactly the shape `mypy --strict` cannot check — the one thing §32.2 adopts it
        for.
        """
        return factory(
            database=database,
            reranker=reranker,
            metering=metering,
            embedding_model=settings.embedding_model,
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            candidate_limit=settings.retrieval_candidate_limit,
            relevance_floor=settings.retrieval_relevance_floor,
            rerank_ceiling=settings.retrieval_rerank_candidates,
        )

    # Rung 3 is billed per session minute; like the scraper above, a browser Eulen has no
    # catalogued price for is never reached (§18.3).
    browser = BrowserFetcher(
        (
            settings.browser_cdp_url
            if metering.prices_vendor(Vendor.HOSTED_BROWSER, datetime.now(UTC))
            else None
        ),
        policy=policy,
    )
    reader = build_markup_reader(settings)
    ladder = FetchLadder(
        policy=policy,
        host_throttle=build_host_throttle(settings, redis),
        firecrawl=firecrawl,
        pacer=pacer,
        browser=browser,
        reader=reader,
    )

    registry = SourceRegistry(outside=partial(NamesWithheld, database=database))
    registry.register(
        library.book_library_visual(
            database=database,
            reranker=reranker,
            embedding_model=settings.embedding_model,
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            candidate_limit=settings.retrieval_candidate_limit,
            relevance_floor=settings.retrieval_relevance_floor,
            embedder=visual_embedder,
            visual_model=settings.visual_embedding_model,
            visual_candidate_limit=settings.retrieval_candidate_limit,
            visual_relevance_floor=settings.retrieval_relevance_floor,
            visual_query_timeout_seconds=settings.visual_embedding_query_timeout_seconds,
            visual_query_attempts=settings.visual_embedding_max_retries + 1,
            metering=metering,
            rerank_ceiling=settings.retrieval_rerank_candidates,
        )
    )
    registry.register(corpus_rung(library.personal_material))
    scholarly = AcademicSource(
        providers=academic,
        pacer=pacer,
        database=database,
        metering=metering,
        reranker=reranker,
        resolver=resolver,
        english_configuration=settings.retrieval_text_search_config_en,
        arabic_configuration=settings.retrieval_text_search_config_ar,
        candidate_limit=settings.retrieval_candidate_limit,
        disabled=disabled,
        authenticated=authenticated_providers(settings),
        rerank_ceiling=settings.retrieval_rerank_candidates,
        arabic_rerank_ceiling=settings.retrieval_rerank_candidates_arabic,
        enrichment=enrichment_providers(settings),
        enrichment_grace_seconds=settings.retrieval_enrichment_grace_seconds,
        preprints=preprints,
    )
    registry.register(scholarly)
    registry.register(
        PaperPassageSource(
            firecrawl=firecrawl,
            pacer=pacer,
            database=database,
            metering=metering,
            reranker=reranker,
            resolver=resolver,
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            # The same breadth rung 3 searches each of its own providers at (§10.7) —
            # §33.1 item 6's redesign gives this rung abstract-level candidates worth
            # discovering at that width, not only the four it can afford to read passages
            # from. One knob for "how wide a provider is searched" across every rung that
            # takes one, rather than a second number this rung alone would need tuning.
            candidate_limit=settings.retrieval_candidate_limit,
            disabled=disabled,
            rerank_ceiling=settings.retrieval_rerank_candidates,
            preprints=preprints,
        )
    )
    web = websearch.WebSearchSource(
        providers=searches,
        ladder=ladder,
        cache=WebCache(ttl=timedelta(hours=settings.web_cache_ttl_hours)),
        database=database,
        reranker=reranker,
        metering=metering,
        pacer=pacer,
        english_configuration=settings.retrieval_text_search_config_en,
        arabic_configuration=settings.retrieval_text_search_config_ar,
        disabled=disabled,
    )
    registry.register(web)

    return KnowledgeRuntime(
        router=Router(
            Cache(redis),
            ttl=timedelta(seconds=settings.router_cache_seconds),
            resolver=resolver,
            output_bound=settings.inference_max_output_tokens_router,
            levels=reasoning_levels(settings),
        ),
        registry=registry,
        reranker=reranker,
        top_k=settings.retrieval_top_k,
        rung_ceiling=settings.retrieval_rung_ceiling,
        descent_seconds=settings.retrieval_descent_timeout_seconds,
        crossref=crossref,
        openalex=openalex,
        firecrawl=firecrawl,
        pacer=pacer,
        preprints=preprints,
        works=WorkFinder(
            crossref=crossref, datacite=datacite, ladder=ladder, reader=reader, pacer=pacer
        ),
        ladder=ladder,
        reader=reader,
        # Every answer is the implementation's own, read when a role reports (§5.3): nothing
        # here restates a rule an implementation already applies.
        extension_checks={
            **{
                f"academic.{provider.name}": partial(scholarly.asks, provider)
                for provider in academic
            },
            "websearch": web.available,
            "fetch.firecrawl": lambda: firecrawl.is_configured,
            "fetch.browser": lambda: browser.is_configured,
            "reranker": lambda: not isinstance(reranker, rerank.NoReranker),
            "embedding.visual": lambda: visual_embedder.is_configured,
        },
    )


__all__ = [
    "STATE_ATTRIBUTE",
    "KnowledgeRuntime",
    "build_academic_providers",
    "build_fetch_policy",
    "build_host_throttle",
    "build_knowledge_runtime",
    "build_provider_pacer",
    "disabled_providers",
]
