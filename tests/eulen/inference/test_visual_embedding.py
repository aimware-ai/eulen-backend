"""The visual-embedding client, against its native route answered in-process (§29.3).

What is held: the document and query formulations the confirmed configuration used, the
retry policy (retryable statuses back off, a rejection does not), each failure typed as the
rest of the inference layer types it, and a pool closed only by the client that opened it.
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

from eulen.inference import visual_embedding
from eulen.inference.client import (
    CapabilityState,
    CredentialReference,
    ProviderError,
    ProviderRejectedRequestError,
    ProviderTimeoutError,
    WireContractViolationError,
)
from eulen.inference.visual_embedding import (
    VisualEmbeddingClient,
    VisualEmbeddingNotConfiguredError,
)
from tests.eulen.knowledge.ingestion.conftest import png

BASE_URL = "https://visual.recorded/v1/inference"
MODEL = "vendor/visual-embedder"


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
            entry_point="VISUAL_EMBEDDING_API_KEY", read=lambda: "visual-recorded-key-0001"
        ),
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
    route = Route({"embeddings": [[0.5, 0.25]], "input_tokens": 812})
    client = _client(route)

    result = await client.embed_document(image=png(), text="A page with a long caption.")

    assert result.vector == (0.5, 0.25)
    assert result.input_tokens == 812
    request = route.requests[0]
    assert str(request.url) == f"{BASE_URL}/{MODEL}"
    assert request.headers["Authorization"] == "Bearer visual-recorded-key-0001"
    assert request.extensions["timeout"]["read"] == 5.0
    [message] = route.bodies[0]["multimodal_inputs"]
    assert message["role"] == "document"
    image, text = message["content"]
    assert text == {"type": "text", "text": "A page wit"}
    encoded = image["image_url"]["url"].removeprefix("data:image/jpeg;base64,")
    picture = Image.open(io.BytesIO(base64.b64decode(encoded)))
    assert picture.format == "JPEG"
    assert max(picture.size) <= 64


async def test_a_page_without_text_sends_only_its_image_and_a_query_only_text() -> None:
    route = Route(
        {"embeddings": [[1.0]], "input_tokens": 0}, {"embeddings": [[1.0]], "input_tokens": 7}
    )
    client = _client(route)

    await client.embed_document(image=png(), text=None)
    query = await client.embed_query("what is mitosis?")

    assert [part["type"] for part in route.bodies[0]["multimodal_inputs"][0]["content"]] == [
        "image_url"
    ]
    assert route.bodies[1]["multimodal_inputs"] == [
        {"role": "query", "content": [{"type": "text", "text": "what is mitosis?"}]}
    ]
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
    route = Route({"embeddings": [[0.5]], "input_tokens": 3})
    caller = threading.current_thread()

    result = await _client(route).embed_document(image=png(), text="A page")

    assert result.vector == (0.5,)
    assert len(threads) == 1
    assert threads[0].ident != caller.ident


@pytest.mark.parametrize(("role", "input_type"), [("query", "query"), ("document", "passage")])
async def test_deepinfra_uses_content_parts_and_preserves_the_retrieval_role(
    role: str, input_type: str
) -> None:
    route = Route(
        {
            "model": MODEL,
            "data": [{"index": 0, "embedding": [0.5, 0.25]}],
            "usage": {"prompt_tokens": 812},
        }
    )
    client = _client(route, base_url="https://api.deepinfra.com/v1/inference")
    result = (
        await client.embed_query("what is mitosis?")
        if role == "query"
        else await client.embed_document(image=png(), text="Mitosis")
    )
    assert result.vector == (0.5, 0.25)
    assert result.input_tokens == 812
    assert str(route.requests[0].url) == "https://api.deepinfra.com/v1/openai/embeddings"
    body = route.bodies[0]
    assert body["model"] == MODEL
    assert body["input_type"] == input_type
    assert "multimodal_inputs" not in body
    [parts] = body["input"]
    assert [part["type"] for part in parts] == (
        ["text"] if role == "query" else ["image_url", "text"]
    )


async def test_a_retryable_status_is_retried_and_then_answers() -> None:
    route = Route(429, 503, {"embeddings": [[0.1]], "input_tokens": 1})

    result = await _client(route).embed_query("q")

    assert result.vector == (0.1,)
    assert len(route.requests) == 3


async def test_a_rejection_is_not_retried() -> None:
    route = Route(400)

    with pytest.raises(ProviderRejectedRequestError):
        await _client(route).embed_query("q")

    assert len(route.requests) == 1


async def test_retries_exhausted_on_a_server_error_is_a_provider_error() -> None:
    route = Route(503)

    with pytest.raises(ProviderError, match="after 3 attempts"):
        await _client(route).embed_query("q")

    assert len(route.requests) == 3


async def test_a_timeout_and_a_transport_failure_are_typed() -> None:
    with pytest.raises(ProviderTimeoutError):
        await _client(Route(httpx2.ReadTimeout("slow"))).embed_query("q")
    with pytest.raises(ProviderError):
        await _client(Route(httpx2.ConnectError("refused"))).embed_query("q")


async def test_an_answer_without_an_embedding_violates_the_wire_contract() -> None:
    with pytest.raises(WireContractViolationError):
        await _client(Route({"embeddings": []})).embed_query("q")


@pytest.mark.parametrize(
    "reported", [None, -1, "12", True], ids=["missing", "negative", "not-an-int", "boolean"]
)
async def test_an_answer_that_cannot_state_its_cost_violates_the_wire_contract(
    reported: object,
) -> None:
    """A billed call whose token count is missing cannot be charged exactly, and charging
    nothing would make it free by accident (§18.9) — so it is refused, and every caller
    already degrades on a refused visual call."""
    answer: dict[str, object] = {"embeddings": [[0.1]]}
    if reported is not None:
        answer["input_tokens"] = reported

    with pytest.raises(WireContractViolationError, match="input token count"):
        await _client(Route(answer)).embed_query("q")


async def test_an_unconfigured_client_is_absent_and_refuses_to_call() -> None:
    client = _client(Route({"embeddings": [[1.0]]}), model=None)

    assert client.capability() is CapabilityState.ABSENT
    assert not client.is_configured
    with pytest.raises(VisualEmbeddingNotConfiguredError):
        await client.embed_query("q")


@pytest.mark.parametrize("vector", [[True], ["0.1"], [0.0], [float("inf")], [None]])
async def test_invalid_vectors_do_not_reach_the_ranking_index(vector: list[object]) -> None:
    response = httpx2.Response(200, content=json.dumps({"embeddings": [vector], "input_tokens": 1}))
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
async def test_a_deepinfra_answer_outside_its_contract_is_refused(answer: object) -> None:
    """The OpenAI-compatible route must answer for the model asked, with exactly one item at
    index 0; anything else could rank a page by another model's vector or the wrong item's."""
    route = Route(httpx2.Response(200, json=answer))
    client = _client(route, base_url="https://api.deepinfra.com/v1/inference")
    with pytest.raises(WireContractViolationError, match="response is invalid"):
        await client.embed_query("q")
