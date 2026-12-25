"""The visual-embedding client, against the gateway's `/embeddings` route answered in-process
(§29.3).

What is held: the document and query formulations, sent as content parts with their retrieval
role as `input_type`; the requested output size; the retry policy (retryable
statuses back off, a rejection does not); each failure typed as the rest of the inference layer
types it; and a pool closed only by the client that opened it.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
from typing import Any

import httpx2
import pytest
from PIL import Image

from eulen.accounts.pricing.catalog import served_by
from eulen.inference import visual_embedding
from eulen.inference.client import (
    CapabilityState,
    CredentialReference,
    ProviderConnectionLostError,
    ProviderError,
    ProviderRejectedRequestError,
    ProviderServerError,
    ProviderTimeoutError,
    WireContractViolationError,
    may_have_been_billed,
)
from eulen.inference.visual_embedding import (
    VisualEmbeddingClient,
    VisualEmbeddingNotConfiguredError,
)
from tests.eulen.knowledge.ingestion.conftest import png

BASE_URL = "https://gateway.recorded/api/v1"
MODEL = "vendor/visual-embedder"
DIMENSIONS = 2


def _answer(vector: list[object], tokens: object = 812, *, model: str = MODEL) -> dict[str, object]:
    """The gateway's answer: one item at index 0, and the tokens it billed."""
    answer: dict[str, object] = {"model": model, "data": [{"index": 0, "embedding": vector}]}
    if tokens is not None:
        answer["usage"] = {"prompt_tokens": tokens}
    return answer


class Route:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.bodies: list[dict[str, Any]] = []
        self.requests: list[httpx2.Request] = []

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        self.bodies.append(json.loads(request.content))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx2.Response):
            return answer
        if isinstance(answer, int):
            return httpx2.Response(answer, text="refused by the route")
        return httpx2.Response(200, json=answer)


def _client(route: Route | None, **overrides: Any) -> VisualEmbeddingClient:
    options: dict[str, Any] = {
        "base_url": BASE_URL,
        "model": MODEL,
        "credential": CredentialReference(
            entry_point="MODEL_GATEWAY_API_KEY", read=lambda: "visual-recorded-key-0001"
        ),
        "dimensions": DIMENSIONS,
        "timeout_seconds": 5.0,
        "max_retries": 2,
        "image_long_side": 64,
        "jpeg_quality": 80,
        "page_text_characters": 10,
        "http_client": (
            httpx2.AsyncClient(transport=httpx2.MockTransport(route.respond))
            if route is not None
            else None
        ),
    }
    options.update(overrides)
    return VisualEmbeddingClient(**options)


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        """The backoff is real; waiting it out would only slow the test."""

    monkeypatch.setattr(asyncio, "sleep", instant)


async def test_a_page_is_embedded_in_the_document_formulation() -> None:
    route = Route(_answer([0.5, 0.25]))
    client = _client(route)

    result = await client.embed_document(image=png(), text="A page with a long caption.")

    assert result.vector == (0.5, 0.25)
    assert result.input_tokens == 812
    request = route.requests[0]
    assert str(request.url) == f"{BASE_URL}/embeddings"
    assert request.headers["Authorization"] == "Bearer visual-recorded-key-0001"
    assert request.extensions["timeout"]["read"] == 5.0
    body = route.bodies[0]
    assert body["model"] == MODEL
    assert body["input_type"] == "search_document"
    assert body["encoding_format"] == "float"
    assert body["provider"] == {"data_collection": "deny"}, "no provider may keep a student's page"
    assert body["dimensions"] == DIMENSIONS
    [entry] = body["input"]
    image, text = entry["content"]
    assert text == {"type": "text", "text": "A page wit"}
    encoded = image["image_url"]["url"].removeprefix("data:image/jpeg;base64,")
    picture = Image.open(io.BytesIO(base64.b64decode(encoded)))
    assert picture.format == "JPEG"
    assert max(picture.size) <= 64


async def test_a_page_without_text_sends_only_its_image_and_a_query_only_text() -> None:
    route = Route(_answer([1.0, 0.5], 0), _answer([1.0, 0.5], 7))
    client = _client(route)

    await client.embed_document(image=png(), text=None)
    query = await client.embed_query("what is mitosis?")

    assert [part["type"] for part in route.bodies[0]["input"][0]["content"]] == ["image_url"]
    assert route.bodies[1]["input"] == [{"content": [{"type": "text", "text": "what is mitosis?"}]}]
    assert route.bodies[1]["input_type"] == "search_query"
    assert query.input_tokens == 7


async def test_the_image_preparation_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page's decode, thumbnail and re-encode measured 95.7 ms
    (`docs/evaluations/tessera/EVALUATION.md` E4), and the ingestion path runs eight of them at a
    time: served on the event loop, every other request in the process would wait behind each
    page's encode.

    Proven by the thread the preparation is observed on, not by the call to
    `asyncio.to_thread` being present.
    """
    preparation = visual_embedding._image_data_uri
    threads: list[threading.Thread] = []

    def observed(image: bytes, *, long_side: int, jpeg_quality: int) -> str:
        threads.append(threading.current_thread())
        return preparation(image, long_side=long_side, jpeg_quality=jpeg_quality)

    monkeypatch.setattr(visual_embedding, "_image_data_uri", observed)
    route = Route(_answer([0.5, 0.5], 3))
    caller = threading.current_thread()

    result = await _client(route).embed_document(image=png(), text="A page")

    assert result.vector == (0.5, 0.5)
    assert len(threads) == 1
    assert threads[0].ident != caller.ident


async def test_a_retryable_status_is_retried_and_then_answers() -> None:
    route = Route(429, 503, _answer([0.1, 0.2], 1))

    result = await _client(route).embed_query("q")

    assert result.vector == (0.1, 0.2)
    assert len(route.requests) == 3
    assert result.retried_attempts == 1, "the 503, not the 429, may be on the invoice (§32.110)"


async def test_a_rejection_is_not_retried() -> None:
    route = Route(400)

    with pytest.raises(ProviderRejectedRequestError):
        await _client(route).embed_query("q")

    assert len(route.requests) == 1


async def test_retries_exhausted_on_a_server_error_is_a_provider_error() -> None:
    route = Route(503)

    with pytest.raises(ProviderServerError, match="after 3 attempts") as raised:
        await _client(route).embed_query("q")

    assert len(route.requests) == 3
    assert raised.value.retried_attempts == 2
    assert may_have_been_billed(raised.value)


async def test_a_rate_limit_that_never_cleared_is_not_taken_to_be_billed() -> None:
    with pytest.raises(ProviderError) as raised:
        await _client(Route(429)).embed_query("q")

    assert not may_have_been_billed(raised.value)
    assert raised.value.retried_attempts == 0


async def test_a_timeout_and_a_transport_failure_are_typed() -> None:
    with pytest.raises(ProviderTimeoutError):
        await _client(Route(httpx2.ReadTimeout("slow"))).embed_query("q")
    for never_left in (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout):
        with pytest.raises(ProviderError) as unreached:
            await _client(Route(never_left("unreached"))).embed_query("q")
        assert not may_have_been_billed(unreached.value), never_left.__name__
    with pytest.raises(ProviderConnectionLostError):
        await _client(Route(httpx2.ReadError("dropped"))).embed_query("q")


async def test_an_answer_that_is_not_json_violates_the_wire_contract() -> None:
    """A page left out of picture search, not a file whose processing fails (`embed_page`)."""
    route = Route(httpx2.Response(200, text="<html>busy</html>"))
    with pytest.raises(WireContractViolationError, match="not JSON"):
        await _client(route).embed_query("q")


async def test_an_answer_without_an_embedding_violates_the_wire_contract() -> None:
    with pytest.raises(WireContractViolationError):
        await _client(Route(_answer([]))).embed_query("q")


@pytest.mark.parametrize(
    "reported", [None, -1, "12", True], ids=["missing", "negative", "not-an-int", "boolean"]
)
async def test_an_answer_that_cannot_state_its_cost_violates_the_wire_contract(
    reported: object,
) -> None:
    """A billed call whose token count is missing cannot be charged exactly, and charging
    nothing would make it free by accident (§18.9) — so it is refused, and every caller
    already degrades on a refused visual call."""
    answer = _answer([0.1, 0.2], reported)

    with pytest.raises(WireContractViolationError, match="input token count"):
        await _client(Route(answer)).embed_query("q")


async def test_an_unconfigured_client_is_absent_and_refuses_to_call() -> None:
    client = _client(Route(_answer([1.0, 0.5])), model=None)

    assert client.capability() is CapabilityState.ABSENT
    assert not client.is_configured
    with pytest.raises(VisualEmbeddingNotConfiguredError):
        await client.embed_query("q")


@pytest.mark.parametrize(
    "vector", [[True, 0.1], ["0.1", 0.1], [0.0, 0.0], [float("inf"), 0.1], [None, 0.1]]
)
async def test_invalid_vectors_do_not_reach_the_ranking_index(vector: list[object]) -> None:
    response = httpx2.Response(200, content=json.dumps(_answer(vector, 1)))
    with pytest.raises(WireContractViolationError, match="invalid vector"):
        await _client(Route(response)).embed_query("q")


async def test_the_client_closes_only_a_pool_it_opened() -> None:
    shared = httpx2.AsyncClient()
    injected = _client(None, http_client=shared)
    await injected.aclose()
    assert not shared.is_closed
    await shared.aclose()

    owning = _client(None)
    assert owning.is_configured
    assert owning.http_client is not None
    await owning.aclose()
    assert owning.http_client.is_closed


@pytest.mark.parametrize(
    "answer",
    [
        [{"index": 0, "embedding": [0.5]}],
        {"model": "another/model", "data": [{"index": 0, "embedding": [0.5]}]},
        {"model": MODEL, "data": {"index": 0, "embedding": [0.5]}},
        {"model": MODEL, "data": []},
        {"model": MODEL, "data": [[0.5]]},
        {"model": MODEL, "data": [{"index": "0", "embedding": [0.5]}]},
        {"model": MODEL, "data": [{"index": 1, "embedding": [0.5]}]},
    ],
    ids=[
        "not-an-object",
        "another-model",
        "data-not-a-list",
        "no-data",
        "item-not-an-object",
        "index-not-an-int",
        "wrong-index",
    ],
)
async def test_an_answer_outside_the_gateway_contract_is_refused(answer: object) -> None:
    """The route must answer for the model asked, with exactly one item at index 0; anything
    else could rank a page by another model's vector or the wrong item's."""
    route = Route(httpx2.Response(200, json=answer))
    client = _client(route)
    with pytest.raises(WireContractViolationError, match="response is invalid"):
        await client.embed_query("q")


def test_the_gateways_name_for_a_model_is_the_same_model_and_another_is_not() -> None:
    assert served_by("cohere/embed-5-fast", "cohere/embed-5-fast")
    assert served_by("cohere/embed-5-fast", "embed-v5.0-fast")
    assert not served_by("cohere/embed-5-fast", "embed-v4.0")
    assert not served_by("cohere/embed-5-fast", None)
