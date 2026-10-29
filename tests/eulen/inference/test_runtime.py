"""Assembly, and the readiness registration §25.5 has been waiting for since Phase 1.

`eulen/observability/health.py` says it in its own docstring: "Phase 2 registers Postgres,
Redis and object storage alongside the clients that can genuinely probe them, and Phase 5
registers provider reachability." This module is the assertion that it did — and that the
three-state distinction holds for the provider exactly as it does for the rest.
"""

from __future__ import annotations

import httpx
import httpx2
import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.client import CapabilityState
from eulen.inference.runtime import (
    INFERENCE,
    InferenceRuntime,
    build_inference_runtime,
    register_inference_dependency,
)
from eulen.observability.health import DependencyRegistry, DependencyState, ReadinessStatus

CONFIGURED = {
    "inference_base_url": "https://inference.test/v1",
    "inference_api_key": "test-credential-0123456789abcdef",
    "inference_model": "deepseek-ai/DeepSeek-V4-Flash-0731",
}


@pytest.fixture
def metering(settings: AppSettings) -> CreditService:
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    return CreditService(
        settings,
        BucketEngine(RedisConnection(settings)),
        stream,
        database=Database(settings),
        overage_purchasable=False,
    )


def _runtime(settings: AppSettings, metering: CreditService) -> InferenceRuntime:
    return build_inference_runtime(
        settings, Database(settings), RedisConnection(settings), metering
    )


async def test_measurement_transport_reaches_the_real_sdk_client(
    settings: AppSettings, metering: CreditService
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": "Qwen/Qwen3-Embedding-0.6B",
                "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 0.0]}],
                "usage": {"prompt_tokens": 7, "total_tokens": 7},
            },
        )

    configured = settings.model_copy(update=CONFIGURED)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        runtime = build_inference_runtime(
            configured,
            Database(configured),
            RedisConnection(configured),
            metering,
            http_client=http,
        )
        try:
            answer = await runtime.metered.client.embed(
                ["Question"], model="Qwen/Qwen3-Embedding-0.6B"
            )
            assert answer.usage.input_tokens == 7
            assert requests[0].url.path == "/v1/embeddings"
        finally:
            await runtime.metered.client.aclose()


def test_an_unconfigured_provider_is_absent_rather_than_failing(
    settings: AppSettings, metering: CreditService
) -> None:
    """§32.44: a development machine with no provider key is not a fault."""
    runtime = _runtime(settings, metering)

    assert runtime.metered.client.capability() is CapabilityState.ABSENT


def test_a_configured_provider_reports_ok_for_configuration_only(
    metering: CreditService,
) -> None:
    """ "Configuration is not availability" — `ok` here is a claim about configuration.

    Whether the endpoint answers is `/health/ready`'s question, and it reports
    `not_checked` until it has actually asked (§10.11, §25.5).
    """
    settings = load_settings(Environment.TEST).model_copy(update=CONFIGURED)

    runtime = _runtime(settings, metering)

    assert runtime.metered.client.capability() is CapabilityState.OK


async def test_readiness_reports_not_configured_where_no_provider_exists(
    settings: AppSettings, metering: CreditService
) -> None:
    registry = DependencyRegistry()
    register_inference_dependency(_runtime(settings, metering), registry)

    states = await registry.evaluate()

    assert states == {INFERENCE: DependencyState.NOT_CONFIGURED}


async def test_readiness_reports_failing_where_the_provider_is_unreachable(
    metering: CreditService,
) -> None:
    """The distinction §25.5 exists for: configured, probed, and it did not answer.

    **And the report does not take the instance out of rotation.** Another service's
    unreachable `/models` endpoint is not this process's unreadiness — a thread read, a
    billing event and an answer already written all still work — so the dependency is
    registered advisory: `failing` in the body, `ready` in the aggregate.
    """
    settings = load_settings(Environment.TEST).model_copy(
        update={**CONFIGURED, "inference_base_url": "http://127.0.0.1:1/v1"}
    )
    registry = DependencyRegistry()
    register_inference_dependency(_runtime(settings, metering), registry)

    states = await registry.evaluate()

    assert states == {INFERENCE: DependencyState.FAILING}
    assert registry.aggregate(states) is ReadinessStatus.READY


def test_the_runtime_exposes_a_tool_registry_for_later_phases_to_fill(
    settings: AppSettings, metering: CreditService
) -> None:
    """Empty here, and registered into by Phases 7, 8 and 10 (§32.33).

    What matters is that there is exactly one registry and that `select_tools` reads it —
    a second registry somewhere else would be a second answer to "what tools does this
    turn offer", and the day they disagree is the day one of them is the real one and
    nobody knows which.
    """
    runtime = _runtime(settings, metering)

    assert runtime.tools.tools == ()


def test_the_readiness_name_discloses_no_vendor(
    settings: AppSettings, metering: CreditService
) -> None:
    """`/health/ready` is unauthenticated, and §21.2 forbids naming internals on it."""
    assert INFERENCE == "inference"
    for vendor in ("deepseek", "deepinfra", "openai"):
        assert vendor not in INFERENCE
