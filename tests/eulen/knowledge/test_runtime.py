"""The retrieval layer's assembly, and where Eulen's outbound limits are decided (§21.4, §32.11).

A small file with a narrow purpose: the *sources* of Eulen's outbound politeness must be
configuration read through one constructor, because §33.1 item 7's harness and the request
path both have to agree about them. A harness that rebuilt the throttle from the same settings
but differently would be measuring itself, and the divergence would never announce itself.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.accounts.pricing.readiness import UnpricedConfigurationError
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.visual_embedding import VisualEmbeddingClient
from eulen.knowledge.external.pacing import UnknownProviderError
from eulen.knowledge.external.throttle import HOST_FETCH_BURST
from eulen.knowledge.library import VisualPageSource
from eulen.knowledge.rerank import HostedReranker
from eulen.knowledge.runtime import (
    build_fetch_policy,
    build_host_throttle,
    build_knowledge_runtime,
    enrichment_providers,
)


async def test_visual_provider_uses_the_shared_receipt_transport() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"database_url": None, "redis_url": None}
    )
    database, redis = Database(settings), RedisConnection(settings)
    async with httpx2.AsyncClient() as client:
        metering = CreditService(
            settings,
            BucketEngine(redis),
            CostLedgerStream(client, api_url=None, token=None, datasource="unused"),
            database=database,
            overage_purchasable=False,
        )
        knowledge = build_knowledge_runtime(settings, database, redis, metering, client)
        source = knowledge.registry.ordered()[0].source
        assert isinstance(source, VisualPageSource)
        assert isinstance(source._embedder, VisualEmbeddingClient)
        assert source._embedder.http_client is client
        await source._embedder.aclose()
        assert not client.is_closed


def unconfigured() -> RedisConnection:
    """A connection that never reaches a server — construction is lazy, and this file is not
    about the broker."""
    return RedisConnection(load_settings(Environment.TEST).model_copy(update={"redis_url": None}))


def test_the_host_throttle_is_built_from_configuration() -> None:
    """**One constructor, so the harness cannot drift from the product.**

    §33.1 item 7's harness calls this same function, which is what makes the count of
    throttled fetches it reports a fact about Eulen rather than about a benchmark.
    """
    settings = load_settings(Environment.TEST).model_copy(
        update={"fetch_host_requests_per_minute": 7, "fetch_host_penalty_seconds": 12.0}
    )

    throttle = build_host_throttle(settings, unconfigured())

    assert throttle._requests_per_minute == 7
    assert throttle._burst == min(7, HOST_FETCH_BURST)
    assert throttle._penalty == timedelta(seconds=12.0)


def test_a_host_limit_below_the_burst_is_capped_rather_than_exempt() -> None:
    """The capacity never exceeds the configured figure, so a deployment that sets a limit
    below one turn's own leg of the descent throttles itself instead of being quietly
    allowed a larger burst than it asked for."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"fetch_host_requests_per_minute": 2}
    )

    assert build_host_throttle(settings, unconfigured())._burst == 2


def test_the_fetch_policy_is_built_from_configuration() -> None:
    """§21.4's identification and bounds, read once and shared by every rung."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "fetch_user_agent": "TestBot/1.0 (+https://example.test/bot)",
            "fetch_timeout_seconds": 3.5,
        }
    )

    policy = build_fetch_policy(settings)

    assert policy.user_agent.startswith("TestBot")
    assert policy.timeout_seconds == 3.5


def test_no_enrichment_provider_is_switched_on_by_default_or_by_a_credential() -> None:
    """A credential's presence is not consent: the founders switch a provider on by naming it, once
    its terms are settled."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"core_api_key": "a-key", "semantic_scholar_api_key": "another"}
    )

    assert settings.retrieval_enrichment_providers == ()
    assert enrichment_providers(settings) == frozenset()


def test_the_named_enrichment_providers_are_the_ones_switched_on() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={"retrieval_enrichment_providers": ("core", "semanticscholar")}
    )

    assert enrichment_providers(settings) == {"core", "semanticscholar"}


@pytest.mark.parametrize("name", ["openalex", "corre", "Core", "brave"])
def test_a_name_that_is_not_an_enrichment_provider_is_a_boot_failure(name: str) -> None:
    """A typo would otherwise run a deployment that believed it had switched a provider on without
    it, and nothing would say so — the rule `disabled_providers` already holds."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"retrieval_enrichment_providers": (name,)}
    )

    with pytest.raises(UnknownProviderError):
        enrichment_providers(settings)


def test_disabling_a_provider_overrides_naming_it_as_enrichment() -> None:
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "retrieval_enrichment_providers": ("core", "semanticscholar"),
            "disabled_retrieval_providers": ("core",),
        }
    )

    assert enrichment_providers(settings) == {"semanticscholar"}


def test_the_grace_and_the_arabic_depth_are_bounded_settings() -> None:
    settings = load_settings(Environment.TEST)

    assert 0.0 <= settings.retrieval_enrichment_grace_seconds <= 4.0
    assert settings.retrieval_rerank_candidates_arabic > 0


# ------------------------------------------------- the hosted reranker's billing and gate ---

RERANKER = "Qwen/Qwen3-Reranker-0.6B"


class _Register(CostLedgerStream):
    """§18.9's register, kept in memory."""

    def __init__(self, client: httpx2.AsyncClient) -> None:
        super().__init__(client, api_url=None, token=None, datasource="unused")
        self.events: list[CostEvent] = []

    async def record(self, *events: CostEvent) -> bool:
        self.events.extend(events)
        return True


def _billed_route(**changes: object) -> AppSettings:
    return load_settings(Environment.TEST).model_copy(
        update={
            "database_url": None,
            "inference_provider": "deepinfra",
            "inference_service_tier": "standard",
            "inference_api_key": "test-credential-0123456789abcdef",
            "retrieval_reranker_base_url": "https://api.deepinfra.com/v1/inference",
            "retrieval_reranker_model": RERANKER,
            **changes,
        }
    )


async def _hosted(settings: AppSettings, client: httpx2.AsyncClient) -> tuple[Any, _Register]:
    register = _Register(client)
    redis = RedisConnection(settings)
    metering = CreditService(
        settings,
        BucketEngine(redis),
        register,
        database=Database(settings),
        overage_purchasable=False,
    )
    knowledge = build_knowledge_runtime(settings, Database(settings), redis, metering, client)
    assert isinstance(knowledge.reranker, HostedReranker)
    return knowledge.reranker, register


async def test_an_uncatalogued_reranker_is_refused_at_startup() -> None:
    """A model with no catalogued price could not be charged to anyone, so the process that
    would serve it does not start — rather than running every turn with the stage silently
    switched off."""
    async with httpx2.AsyncClient() as client:
        with pytest.raises(UnpricedConfigurationError) as refused:
            await _hosted(
                _billed_route(redis_url=None, retrieval_reranker_model="vendor/uncatalogued"),
                client,
            )

    assert "RETRIEVAL_RERANKER_MODEL=vendor/uncatalogued" in refused.value.problems[0]


async def test_a_catalogued_reranker_may_spend_while_the_platform_fuse_is_open(
    redis_url: str,
) -> None:
    async with httpx2.AsyncClient() as client:
        reranker, _ = await _hosted(_billed_route(redis_url=redis_url), client)
        assert reranker.allowed is not None
        assert await reranker.allowed() is None


async def test_a_reranker_is_priced_by_its_own_route_not_the_inference_account(
    redis_url: str,
) -> None:
    """Text models served elsewhere still bill the rerank route's provider, so the gate reads
    the route — pricing it under `INFERENCE_PROVIDER` would find no entry and stop the stage.

    The deployment is made coherent with itself as well: the fuse refuses a ceiling for an
    account nothing bills under, so a deployment whose inference provider is not the default
    carries that provider's ceiling under its own name (§18.9)."""
    elsewhere = "another-provider"
    ceilings = dict(load_settings(Environment.TEST).spend_ceilings_usd)
    ceilings[elsewhere] = ceilings.pop("deepinfra")
    async with httpx2.AsyncClient() as client:
        reranker, _ = await _hosted(
            _billed_route(
                redis_url=redis_url,
                inference_provider=elsewhere,
                spend_ceilings_usd=ceilings,
            ),
            client,
        )
        assert reranker.allowed is not None
        assert await reranker.allowed() is None


async def test_a_rerank_no_action_asked_for_is_recorded_as_platform_reranking(
    redis_url: str,
) -> None:
    """The fallback for a rerank with no triggering action (§32.83): priced at the catalogued
    rate, filed under reranking, and attributed to no student."""
    async with httpx2.AsyncClient() as client:
        reranker, register = await _hosted(_billed_route(redis_url=redis_url), client)
        assert reranker.record is not None

        await reranker.record(
            ModelCall(
                purpose=ComputePurpose.RERANKING,
                model_requested=RERANKER,
                occurred_at=datetime.now(UTC),
                input_tokens=217,
            )
        )

    [event] = register.events
    row = event.as_row()
    assert row["purpose"] == ComputePurpose.RERANKING.value
    assert row["model"] == RERANKER
    assert row["input_tokens"] == 217
    assert not row["user_id"] and not row["reservation_id"]
    assert Decimal(row["real_cost_usd"]) > 0
