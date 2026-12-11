"""`tools/capacity_sim/provider.py`: DeepSeek's and the gateway's documented contracts, as the
backend meets them.

Every test drives the provider through the backend's own client code — `InferenceClient`,
`StructuredOutput`, `OidcIdentityProvider` — over an in-process ASGI transport, so what is
proven is that the double answers the bytes production code sends, not a rebuilt copy of them.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import httpx2
import pytest
import uvicorn
from pydantic import BaseModel

from config import Environment, load_settings
from eulen.accounts.identity import LAUNCH_PROVIDER, OidcIdentityProvider
from eulen.accounts.ledger import Purpose
from eulen.accounts.reasoning import ReasoningLevels
from eulen.agent.deep_research import DeepResearchPlan, NextTasks
from eulen.inference.client import (
    ContentDelta,
    CredentialReference,
    Finished,
    InferenceClient,
    InferenceRequest,
    ProviderError,
    ReasoningDelta,
    UsageReported,
)
from eulen.inference.structured import StructuredOutput
from eulen.inference.wire import Message
from eulen.knowledge.routing import RoutingDecision
from eulen.memory.consolidation import ReviewJudgement
from eulen.memory.lifecycle import MemoryJudgements
from tests.eulen.inference.conftest import LEVELS
from tools.capacity_sim.evidence import Empirical, TimingModel, load
from tools.capacity_sim.identity import AUDIENCE, ISSUER, SigningKey
from tools.capacity_sim.provider import (
    API_KEY,
    CHAT_MODEL,
    Behaviour,
    Provider,
    build_app,
    structured_answer,
    turn_marker,
    unit_vector,
)

CONTEXT_WINDOW = load_settings(Environment.TEST).inference_context_window_tokens
"""The served window this client is built with, so its classification is the product's.

The simulator answers the contract's failures rather than an overflow's; what matters is that
the client under test carries the same window a deployment configures, so the number comes
from settings rather than from a literal chosen here.
"""

MODEL = CHAT_MODEL
EMBEDDER = "qwen/qwen3-embedding-4b"
CAPS = {"none": 16_000, "low": 16_000, "high": 32_000, "max": 48_000}


def timing(*, rate: float = 5_000.0, lengths: tuple[float, ...] = (40.0,)) -> TimingModel:
    """The committed model's shape with near-zero delays, so contract tests run in milliseconds."""
    real = load()
    return TimingModel(
        ttft_intercept_seconds=0.001,
        ttft_seconds_per_uncached_token=0.0,
        ttft_factor=Empirical((1.0,)),
        decode_tokens_per_second=Empirical((rate,)),
        turn_overhead_seconds=real.turn_overhead_seconds,
        output_tokens={key: Empirical(lengths) for key in real.output_tokens},
        reasoning_share={key: Empirical((0.5,)) for key in real.reasoning_share},
    )


def provider(behaviour: Behaviour | None = None, **kwargs: Any) -> Provider:
    return Provider(timing(**kwargs), behaviour or Behaviour(), SigningKey.generate(), seed=1)


IN_PROCESS: Any = object()


def client(
    served: Provider,
    *,
    base_url: str = "http://provider.test/deepseek",
    transport: Any = IN_PROCESS,
    levels: ReasoningLevels | None = None,
) -> InferenceClient:
    """The backend's client, over an in-process transport or (`transport=None`) a real socket."""
    http = (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(served)))
        if transport is IN_PROCESS
        else None
    )
    return InferenceClient(
        base_url=base_url,
        model=MODEL,
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: API_KEY),
        timeout_seconds=30.0,
        stream_deadline_seconds=60.0,
        max_retries=0,
        attachment_byte_budget=65_536,
        max_output_tokens=CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=http,
        levels=levels,
    )


def chat(content: str = "Explain mitosis. [sim:0123456789abcdef]") -> InferenceRequest:
    return InferenceRequest(messages=(Message.user(content),), purpose=Purpose.CHAT, effort="high")


async def test_a_stream_reasons_then_answers_then_reports_usage() -> None:
    served = provider()
    events = [event async for event in client(served).stream(chat())]
    kinds = [type(event) for event in events]
    first_content = kinds.index(ContentDelta)
    assert ReasoningDelta in kinds[:first_content]
    assert ReasoningDelta not in kinds[first_content:]
    assert kinds[-2:] == [UsageReported, Finished]
    usage = next(event for event in events if isinstance(event, UsageReported)).usage
    assert usage.output_tokens == 40
    assert usage.reasoning_tokens == 20
    assert usage.cached_input_tokens == 0
    assert usage.model_served == MODEL
    assert served.ledger.in_flight[MODEL] == 0
    assert served.ledger.outcomes["ok"] == 1


async def test_a_truncated_stream_says_length() -> None:
    served = provider(lengths=(50_000.0,), rate=1_000_000.0)
    events = [event async for event in client(served).stream(chat())]
    finished = next(event for event in events if isinstance(event, Finished))
    assert finished.finish_reason == "length"


@pytest.mark.parametrize(
    ("model", "purpose"),
    [
        (RoutingDecision, Purpose.ROUTER),
        (MemoryJudgements, Purpose.MEMORY_LIFECYCLE),
        (ReviewJudgement, Purpose.MEMORY_LIFECYCLE),
        (DeepResearchPlan, Purpose.DEEP_RESEARCH_PLAN),
        (NextTasks, Purpose.DEEP_RESEARCH_PLAN),
    ],
)
async def test_every_structured_answer_validates_first_time(
    model: type[BaseModel], purpose: Purpose
) -> None:
    served = provider()
    result = await StructuredOutput(client(served)).parse(
        InferenceRequest(
            messages=(Message.user("q [sim:0123456789abcdef]"),),
            purpose=purpose,
            effort="low",
        ),
        model,
    )
    assert isinstance(result.value, model)
    assert result.discarded == ()
    assert served.ledger.by_purpose[purpose.value] == 1


def test_the_router_asks_for_retrieval_at_the_configured_share() -> None:
    rng = random.Random(0)
    answers = [
        json.loads(structured_answer("RoutingDecision", Behaviour(retrieval_share=0.3), rng))
        for _ in range(4000)
    ]
    share = sum(answer["needs_retrieval"] for answer in answers) / len(answers)
    assert share == pytest.approx(0.3, abs=0.03)


def test_an_unknown_response_model_is_refused() -> None:
    with pytest.raises(ValueError, match="No structured answer"):
        structured_answer("Unheard", Behaviour(), random.Random(0))


@asynccontextmanager
async def listening(served: Provider) -> AsyncIterator[str]:
    """The provider on a real loopback socket, as the simulation runs it.

    `httpx.ASGITransport` collects a whole response before returning it, so a stream in flight
    can only be observed over a real server.
    """
    server = uvicorn.Server(
        uvicorn.Config(build_app(served), host="127.0.0.1", port=0, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def test_the_limit_refuses_with_429_and_frees_the_slot_when_a_client_leaves() -> None:
    gate = asyncio.Event()
    served = provider(Behaviour(concurrency_limit=1), rate=20.0, lengths=(4000.0,))
    async with listening(served) as url:
        inference = client(served, base_url=f"{url}/deepseek", transport=None)

        async def hold() -> None:
            async for event in inference.stream(chat()):
                if isinstance(event, ReasoningDelta):
                    gate.set()

        holder = asyncio.create_task(hold())
        await gate.wait()
        assert served.ledger.in_flight[MODEL] == 1
        with pytest.raises(ProviderError, match="429"):
            await inference.complete(chat())
        assert served.ledger.outcomes["over_limit_429"] == 1
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        for _ in range(100):
            if served.ledger.in_flight[MODEL] == 0:
                break
            await asyncio.sleep(0.02)
        assert served.ledger.in_flight[MODEL] == 0
        assert served.ledger.outcomes["client_gone"] == 1
        assert served.ledger.peak_in_flight[MODEL] == 1


async def test_a_busy_model_refuses_under_the_limit() -> None:
    served = provider(Behaviour(busy_429_probability=1.0))
    with pytest.raises(ProviderError):
        await client(served).complete(chat())
    assert served.ledger.outcomes == {"busy_429": 1}
    assert served.ledger.in_flight[MODEL] == 0


async def test_an_outage_answers_503() -> None:
    served = provider(Behaviour(outage=True))
    with pytest.raises(ProviderError, match="503"):
        await client(served).complete(chat())
    assert served.ledger.outcomes == {"outage_503": 1}


async def test_a_wrong_key_is_unauthorised() -> None:
    served = provider()
    transport = httpx.ASGITransport(app=build_app(served))
    async with httpx.AsyncClient(transport=transport, base_url="http://provider.test") as raw:
        response = await raw.post(
            "/deepseek/chat/completions",
            headers={"Authorization": "Bearer something-else"},
            json={"model": MODEL, "messages": []},
        )
    assert response.status_code == 401


async def test_embeddings_are_unit_vectors_of_the_schema_dimension() -> None:
    served = provider()
    gateway = client(served, base_url="http://provider.test/api/v1")
    embedded = await gateway.embed(["one", "two"], model=EMBEDDER)
    assert [len(vector) for vector in embedded.vectors] == [1024, 1024]
    for vector in embedded.vectors:
        assert math.sqrt(sum(value * value for value in vector)) == pytest.approx(1.0, abs=1e-3)
    assert embedded.usage.input_tokens > 0
    assert unit_vector("one", 1024) == list(embedded.vectors[0])


async def native(served: Provider, path: str, body: dict[str, Any]) -> httpx.Response:
    transport = httpx.ASGITransport(app=build_app(served))
    async with httpx.AsyncClient(transport=transport, base_url="http://provider.test") as raw:
        return await raw.post(path, headers={"Authorization": f"Bearer {API_KEY}"}, json=body)


async def test_rerank_and_visual_embedding_answer_the_gateways_shapes() -> None:
    served = provider()
    rerank = await native(
        served,
        "/api/v1/rerank",
        {"model": "cohere/rerank-5-fast", "query": "q", "documents": ["a", "b", "c"], "top_n": 2},
    )
    assert rerank.status_code == 200
    results = rerank.json()["results"]
    assert len(results) == 2 and {result["index"] for result in results} <= {0, 1, 2}
    assert results[0]["relevance_score"] >= results[1]["relevance_score"]
    assert rerank.json()["usage"]["total_tokens"] > 0
    visual = await native(
        served,
        "/api/v1/embeddings",
        {
            "model": "cohere/embed-5-fast",
            "input": [{"content": [{"type": "text", "text": "page"}]}],
            "input_type": "search_document",
            "dimensions": 2048,
        },
    )
    assert visual.status_code == 200
    assert len(visual.json()["data"][0]["embedding"]) == 2048
    assert visual.json()["usage"]["prompt_tokens"] > 0


async def test_the_catalogue_declares_the_levels_the_probe_checks() -> None:
    """Readiness reads `effort.supported_levels` from the chat catalogue; the configured
    levels must all be served, `none` excepted."""
    served = provider()
    await client(served, levels=LEVELS).probe()


async def test_a_gateway_model_is_unlimited_unless_a_scenario_says_otherwise() -> None:
    served = provider(Behaviour(concurrency_limit=1))
    assert served.admit(EMBEDDER, gateway=True) is None
    assert served.admit(EMBEDDER, gateway=True) is None
    limited = provider(Behaviour(gateway_concurrency_limit=1))
    assert limited.admit(EMBEDDER, gateway=True) is None
    assert limited.admit(EMBEDDER, gateway=True) == "over_limit_429"


async def test_behaviour_changes_mid_run_and_rejects_unknown_fields() -> None:
    served = provider()
    transport = httpx.ASGITransport(app=build_app(served))
    async with httpx.AsyncClient(transport=transport, base_url="http://provider.test") as raw:
        changed = await raw.post("/_sim/behaviour", json={"concurrency_limit": 7})
        refused = await raw.post("/_sim/behaviour", json={"limit": 7})
        invalid = await raw.post("/_sim/behaviour", json={"busy_429_probability": 2})
        metrics = await raw.get("/_sim/metrics")
    assert changed.status_code == 200 and served.behaviour.concurrency_limit == 7
    assert refused.status_code == 422 and invalid.status_code == 422
    assert metrics.json()["behaviour"]["concurrency_limit"] == 7
    assert served.ledger.behaviour_changes[0]["changes"] == {"concurrency_limit": 7}


async def test_a_token_minted_here_verifies_through_the_backend_verifier() -> None:
    served = provider()
    transport = httpx2.ASGITransport(app=build_app(served))
    async with httpx2.AsyncClient(transport=transport) as http:
        verifier = OidcIdentityProvider(
            http,
            provider=LAUNCH_PROVIDER,
            issuer=ISSUER,
            jwks_url="http://provider.test/.well-known/jwks.json",
            audience=AUDIENCE,
            cache_seconds=600,
        )
        identity = await verifier.verify(served.key.token("subject-1", "s@capacity-sim.invalid"))
    assert identity.subject == "subject-1"
    assert identity.email_verified is True


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ([{"role": "user", "content": "plain"}], None),
        ([{"role": "user", "content": "a [sim:0000000000000001]"}], "0000000000000001"),
        (
            [
                {"role": "user", "content": "old [sim:0000000000000001]"},
                {"role": "assistant", "content": "answer"},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "new [sim:00000000000000ff]"}],
                },
            ],
            "00000000000000ff",
        ),
    ],
)
def test_the_turn_marker_is_the_latest_in_the_prompt(
    messages: list[dict[str, Any]], expected: str | None
) -> None:
    assert turn_marker(messages) == expected


def test_behaviour_validates_its_fields() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Behaviour(concurrency_limit=0)
    with pytest.raises(ValueError, match="probability"):
        Behaviour(error_5xx_probability=-0.1)
    with pytest.raises(ValueError, match="non-negative"):
        Behaviour(stall_seconds=-1)
    with pytest.raises(ValueError, match="Unknown"):
        Behaviour().updated({"nope": 1})
