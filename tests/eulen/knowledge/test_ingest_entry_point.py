"""The `ingest` process: run-and-release, and the exit codes that keep a run legible
(§30.1, §32.1, plan §0.5).

**A run against no manifest exits zero.** That is not leniency — it is plan §0.5 and §10.1.1
working: the book-library scanning operation is produced outside engineering, and an absent or
incomplete corpus is ordinary fallback rather than failure. The `ingest` image completing with
nothing ingested *is* the phase passing.

The three exit codes are separated for the reason `tools/retrieval_eval.py` separates its own:
a run that could not start and a run that started and had documents fail are different
problems with different fixes, and collapsing them would let an ingestion that silently stopped
ingesting look exactly like one that ingested everything.
"""

from __future__ import annotations

from typing import Any

import pytest

from config import Environment, load_settings
from config.base import AppSettings, ServiceRole
from eulen.inference.client import InferenceClient
from eulen.knowledge import corpus, ingest
from eulen.knowledge.ingestion.batch import BatchReport, DocumentOutcome
from eulen.knowledge.models import EMBEDDING_DIMENSIONS, VISUAL_EMBEDDING_DIMENSIONS
from tests.eulen.inference.conftest import CONTEXT_WINDOW, OUTPUT_CAPS


@pytest.fixture
def settings() -> AppSettings:
    return load_settings(Environment.TEST)


def _chunk_vector(*head: float) -> list[float]:
    """A `vector(1024)` the schema holds, whose first elements are `head`.

    The adapters answer for the *schema* now: a provider reply that is not the column's width
    is refused as a contract violation (`storable_embedding`), so a fixture whose vectors are
    two elements long would be testing the refusal rather than the path it means to.
    """
    return [*head, *[0.0] * (EMBEDDING_DIMENSIONS - len(head))]


def _page_vector(*head: float) -> list[float]:
    return [*head, *[0.0] * (VISUAL_EMBEDDING_DIMENSIONS - len(head))]


def test_the_service_role_is_a_fact_about_the_entry_point(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings
) -> None:
    """The same reasoning `eulen/scheduler.py` and `eulen/worker.py` record.

    The role answers "which process emitted this log line" during an incident, which is
    exactly when nobody can check what the environment was.
    """
    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    assert ingest.ingest_settings().service_role is ServiceRole.INGEST


def test_a_completed_run_exits_zero(monkeypatch: pytest.MonkeyPatch, settings: AppSettings) -> None:
    """Plan §9's last verification item, at the process boundary."""
    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    async def empty(_settings: AppSettings) -> BatchReport:
        return BatchReport()

    monkeypatch.setattr(ingest, "run", empty)

    assert ingest.main() == ingest.EXIT_OK


def test_a_run_with_failed_documents_exits_partial(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings
) -> None:
    """One book's failure never stops the corpus, and the exit code says the run was not
    clean without saying it could not happen."""
    import uuid

    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    async def partial(_settings: AppSettings) -> BatchReport:
        report = BatchReport()
        report.record(
            DocumentOutcome(document_id=uuid.uuid4(), status="failed", reason="parse_failed")
        )
        return report

    monkeypatch.setattr(ingest, "run", partial)

    assert ingest.main() == ingest.EXIT_PARTIAL


def test_a_run_that_could_not_start_exits_unrunnable(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings
) -> None:
    """A broken run and a failed document are different problems with different fixes."""
    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    async def unrunnable(_settings: AppSettings) -> BatchReport:
        raise RuntimeError("no database")

    monkeypatch.setattr(ingest, "run", unrunnable)

    assert ingest.main() == ingest.EXIT_UNRUNNABLE


def test_the_three_exit_codes_are_distinct() -> None:
    assert len({ingest.EXIT_OK, ingest.EXIT_PARTIAL, ingest.EXIT_UNRUNNABLE}) == 3


# ----------------------------------------------------------------- the embedder ---


def test_no_embedding_model_means_no_embedder(settings: AppSettings) -> None:
    """§32.44: a corpus ingested without embeddings is a corpus §10.5's lexical arm still
    ranks — §11.6's degradation rather than a run that failed."""
    client = InferenceClient(
        base_url=None,
        model=None,
        credential=_credential(),
        timeout_seconds=1.0,
        max_retries=0,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
    )

    assert corpus.build_embedder(client, None) is None
    assert corpus.build_embedder(client, "qwen/qwen3-embedding-4b") is None


async def test_an_unreachable_provider_degrades_to_no_vectors(
    settings: AppSettings,
) -> None:
    """`None` rather than a raise, so the absence is a value the ingestor branches on instead
    of an exception every call site has to catch."""
    import httpx2

    def refuse(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"error": "unavailable"})

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=1.0,
        max_retries=0,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)),
    )
    embed = corpus.build_embedder(client, "qwen/qwen3-embedding-4b")
    assert embed is not None

    embedded = await embed(("a chunk of a textbook",))
    assert embedded.vectors is None
    # Nothing answered, but a gateway may bill a failed request's prompt (§32.110).
    [estimate] = embedded.calls
    assert estimate.estimated
    assert estimate.input_tokens > 0


async def test_a_refused_request_records_nothing(settings: AppSettings) -> None:
    """A `4xx` ran nothing, so nothing is on the record."""
    import httpx2

    def refuse(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": {"message": "invalid"}})

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=1.0,
        max_retries=0,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)),
    )
    embed = corpus.build_embedder(client, "qwen/qwen3-embedding-4b")
    assert embed is not None

    embedded = await embed(("a chunk of a textbook",))

    assert embedded.vectors is None
    assert embedded.calls == ()


async def test_an_attempt_a_server_error_ended_is_recorded_beside_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§32.110: the retried attempt sent the same input, so the answer's count estimates it."""
    import httpx2

    monkeypatch.setattr("eulen.inference.client._retry_delay", lambda *_: 0.0)
    replies = [
        httpx2.Response(503, json={"error": "unavailable"}),
        httpx2.Response(
            200,
            json={
                "object": "list",
                "data": [{"object": "embedding", "index": 0, "embedding": _chunk_vector(0.1, 0.2)}],
                "model": "qwen/qwen3-embedding-4b",
                "usage": {"prompt_tokens": 4, "total_tokens": 4},
            },
        ),
    ]

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=5.0,
        max_retries=1,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _: replies.pop(0))),
    )
    embed = corpus.build_embedder(client, "qwen/qwen3-embedding-4b")
    assert embed is not None

    embedded = await embed(("first chunk",))

    assert embedded.vectors == (_chunk_vector(0.1, 0.2),)
    answered, retried = embedded.calls
    assert (answered.estimated, answered.input_tokens) == (False, 4)
    assert (retried.estimated, retried.input_tokens) == (True, 4)


async def test_a_reachable_provider_returns_vectors() -> None:
    """The ordinary path: §18.9 Group C's corpus embedding, batched per document."""
    import httpx2

    def answer(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"object": "embedding", "index": 0, "embedding": _chunk_vector(0.1, 0.2)},
                    {"object": "embedding", "index": 1, "embedding": _chunk_vector(0.3, 0.4)},
                ],
                "model": "qwen/qwen3-embedding-4b",
                "usage": {"prompt_tokens": 4, "total_tokens": 4},
            },
        )

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=5.0,
        max_retries=0,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(answer)),
    )
    embed = corpus.build_embedder(client, "qwen/qwen3-embedding-4b")
    assert embed is not None

    embedded = await embed(("first chunk", "second chunk"))

    assert embedded.vectors == (_chunk_vector(0.1, 0.2), _chunk_vector(0.3, 0.4))
    # The call the provider billed, reported so whoever caused it can be charged (§18.9).
    [call] = embedded.calls
    assert call.input_tokens == 4
    assert call.model_served == "qwen/qwen3-embedding-4b"


def _route(*, limit: int, short_by: int = 0, seen: list[int] | None = None) -> InferenceClient:
    """A provider that refuses more than `limit` inputs per request, as the real route does
    above 1,024, and answers each input with a vector naming the input it came from."""
    import json

    import httpx2

    def answer(request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        if seen is not None:
            seen.append(len(texts))
        if len(texts) > limit:
            return httpx2.Response(422, json={"detail": "too many inputs"})
        data = [
            {"object": "embedding", "index": i, "embedding": _chunk_vector(float(text.split()[-1]))}
            for i, text in enumerate(texts[: len(texts) - short_by])
        ]
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "data": data,
                "model": "qwen/qwen3-embedding-4b",
                "usage": {"prompt_tokens": len(texts), "total_tokens": len(texts)},
            },
        )

    return InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=5.0,
        max_retries=0,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(answer)),
    )


async def test_a_textbook_larger_than_one_request_still_gets_every_vector() -> None:
    """**The defect this bound fixes.** The route refuses more than 1,024 inputs, and a
    textbook is thousands of chunks: sent whole, the refusal became `None` and the book was
    indexed lexically only. Batched, every chunk gets its own vector, in order."""
    seen: list[int] = []
    embed = corpus.build_embedder(_route(limit=1024, seen=seen), "qwen/qwen3-embedding-4b")
    assert embed is not None
    chunks = tuple(f"chunk {i}" for i in range(2_600))

    embedded = await embed(chunks)

    assert embedded.vectors is not None
    assert [vector[0] for vector in embedded.vectors] == [float(i) for i in range(2_600)]
    assert max(seen) <= corpus.EMBEDDING_BATCH
    assert sum(seen) == 2_600
    assert len(embedded.calls) == len(seen)


async def test_a_reply_short_of_vectors_embeds_nothing() -> None:
    """Callers zip vectors onto chunks; a short reply would shift every later vector onto
    the wrong chunk, which is worse than having none."""
    embed = corpus.build_embedder(_route(limit=1024, short_by=1), "qwen/qwen3-embedding-4b")
    assert embed is not None

    embedded = await embed(tuple(f"chunk {i}" for i in range(10)))
    assert embedded.vectors is None
    # The provider answered, so the call was billed and is still reported.
    assert len(embedded.calls) == 1


async def test_one_refused_batch_embeds_nothing_rather_than_half_a_document() -> None:
    """All or nothing: a half-embedded book would rank its embedded chunks above its own
    unembedded ones on the vector arm."""
    embed = corpus.build_embedder(
        _route(limit=corpus.EMBEDDING_BATCH - 1), "qwen/qwen3-embedding-4b"
    )
    assert embed is not None

    embedded = await embed(tuple(f"chunk {i}" for i in range(corpus.EMBEDDING_BATCH + 5)))
    assert embedded.vectors is None
    assert embedded.calls == ()


def _credential() -> Any:
    from eulen.inference.client import CredentialReference

    return CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: "k" * 32)


def _answering(vector: list[float]) -> InferenceClient:
    """A provider that answers every input with `vector`.

    Written as raw JSON with `allow_nan` rather than through httpx2's `json=`, because two of
    the shapes under test — a `NaN` and an infinity — are not JSON, and httpx2 refuses to
    encode them. A provider emitting them is emitting non-standard JSON that the standard
    library's parser accepts, which is exactly how both clients read it.
    """
    import json

    import httpx2

    def answer(_request: httpx2.Request) -> httpx2.Response:
        body = json.dumps(
            {
                "object": "list",
                "data": [{"object": "embedding", "index": 0, "embedding": vector}],
                "model": "qwen/qwen3-embedding-4b",
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
            allow_nan=True,
        )
        return httpx2.Response(200, content=body, headers={"content-type": "application/json"})

    return InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=5.0,
        max_retries=0,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(answer)),
    )


@pytest.mark.parametrize(
    "broken",
    [
        [0.1] * (EMBEDDING_DIMENSIONS - 1),
        [float("nan"), *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
        [float("inf"), *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
        [4e38, *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
    ],
    ids=["wrong-dimensions", "nan", "infinity", "overflow"],
)
async def test_a_vector_the_schema_cannot_store_embeds_nothing(broken: list[float]) -> None:
    """Problem 4's three shapes, refused where the provider's answer enters.

    A wrong width, a value that is not finite, and a magnitude past `float4`'s largest finite
    each used to reach the write, where pgvector refused them and the whole document — chunks
    included — rolled back with the transaction. Here the document is indexed lexically only,
    which is the degradation `build_embedder` already applies to a short reply; the call is
    still reported, because the provider was paid whether or not its answer was usable.
    """
    embed = corpus.build_embedder(_answering(broken), "qwen/qwen3-embedding-4b")
    assert embed is not None

    embedded = await embed(("a chunk of a textbook",))

    assert embedded.vectors is None
    assert len(embedded.calls) == 1


# ------------------------------------------------------------ the page embedder ---


def _visual(
    respond: Any,
    *,
    model: str | None = "vendor/visual-embedder",
    base_url: str = "https://gateway.recorded/api/v1",
) -> Any:
    import httpx2

    from eulen.inference.client import CredentialReference
    from eulen.inference.visual_embedding import VisualEmbeddingClient

    return VisualEmbeddingClient(
        base_url=base_url,
        model=model,
        credential=CredentialReference(entry_point="MODEL_GATEWAY_API_KEY", read=lambda: "k" * 32),
        timeout_seconds=5.0,
        max_retries=0,
        image_long_side=64,
        jpeg_quality=80,
        page_text_characters=10,
        dimensions=VISUAL_EMBEDDING_DIMENSIONS,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )


def test_no_visual_model_or_no_route_means_no_page_embedder() -> None:
    import httpx2

    def unused(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("nothing should be sent")

    assert ingest.build_page_embedder(_visual(unused), None) is None
    assert ingest.build_page_embedder(_visual(unused, model=None), "vendor/visual-embedder") is None


async def test_a_page_is_embedded_or_left_unrankable_when_the_route_refuses() -> None:
    """A refused page is a page the book library cannot rank visually — never a failed
    document, which is `build_embedder`'s degradation one layer further out."""
    import httpx2

    from tests.eulen.knowledge.ingestion.conftest import png

    answers = [
        httpx2.Response(
            200,
            json={
                "model": "vendor/visual-embedder",
                "data": [{"index": 0, "embedding": _page_vector(0.5, 0.25)}],
                "usage": {"prompt_tokens": 812},
            },
        ),
        httpx2.Response(400),
    ]

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return answers.pop(0)

    embed_page = ingest.build_page_embedder(_visual(respond), "vendor/visual-embedder")
    assert embed_page is not None

    embedded = await embed_page(png(), "a page")
    refused = await embed_page(png(), None)

    assert embedded.vector == _page_vector(0.5, 0.25)
    assert embedded.call is not None and embedded.call.input_tokens == 812
    assert (refused.vector, refused.call) == (None, None)


async def test_a_route_that_refuses_images_leaves_a_page_unrankable_and_uncharged() -> None:
    """A model that refuses image input — the shape the previous provider returned for every
    page image in runs 38653681585 and 38657402822 — replayed through the production route:
    the page gets no vector, no call is charged, the request was the document-role page the
    gateway is sent, and the run's later pages are not sent to a route that refuses images."""
    import json

    import httpx2

    from tests.eulen.knowledge.ingestion.conftest import png

    sent: list[dict[str, Any]] = []
    refusal = {
        "error": {
            "message": "Model cohere/embed-5-fast does not accept image input",
            "type": "invalid_request_error",
            "param": "messages",
            "code": None,
        }
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(405, json=refusal)

    model = "cohere/embed-5-fast"
    embed_page = ingest.build_page_embedder(_visual(respond, model=model), model)
    assert embed_page is not None

    refused = await embed_page(png(), "a page")
    not_sent = await embed_page(png(), "the next page")

    assert (refused.vector, refused.call) == (None, None)
    assert (not_sent.vector, not_sent.call) == (None, None)
    # The model refuses images, not this page: the run stops sending them after the first.
    [body] = sent
    assert body["input_type"] == "search_document"
    assert [part["type"] for part in body["input"][0]["content"]] == ["image_url", "text"]


async def test_a_page_specific_refusal_does_not_stop_the_runs_other_pages() -> None:
    import httpx2

    from tests.eulen.knowledge.ingestion.conftest import png

    answers = [
        httpx2.Response(400, json={"error": {"message": "image too large"}}),
        httpx2.Response(
            200,
            json={
                "model": "vendor/visual-embedder",
                "data": [{"index": 0, "embedding": _page_vector(0.5, 0.25)}],
                "usage": {"prompt_tokens": 812},
            },
        ),
    ]

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return answers.pop(0)

    embed_page = ingest.build_page_embedder(_visual(respond), "vendor/visual-embedder")
    assert embed_page is not None

    refused = await embed_page(png(), "an oversized page")
    embedded = await embed_page(png(), "the next page")

    assert (refused.vector, refused.call) == (None, None)
    assert embedded.vector == _page_vector(0.5, 0.25)


async def test_a_run_over_no_manifest_completes_with_nothing_ingested(
    database_settings: AppSettings,
) -> None:
    """The whole process body against the real database, with no corpus staged: plan §0.5's
    ordinary fallback, reached through every constructor the image runs."""
    report = await ingest.run(database_settings)

    assert report.ingested == 0
    assert not report.failed


async def test_an_unavailable_route_leaves_only_that_page_unrankable() -> None:
    """A timeout or a server failure says nothing about the model's capability, so unlike a
    405 it does not stop the run: the next page is still sent, and embedded when it answers."""
    import httpx2

    from tests.eulen.knowledge.ingestion.conftest import png

    answers: list[httpx2.Response | Exception] = [
        httpx2.ReadTimeout("the route did not answer"),
        httpx2.Response(503, json={"error": "overloaded"}),
        httpx2.Response(
            200,
            json={
                "model": "vendor/visual-embedder",
                "data": [{"index": 0, "embedding": _page_vector(0.5, 0.25)}],
                "usage": {"prompt_tokens": 812},
            },
        ),
    ]

    def respond(_request: httpx2.Request) -> httpx2.Response:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    embed_page = ingest.build_page_embedder(_visual(respond), "vendor/visual-embedder")
    assert embed_page is not None

    timed_out = await embed_page(png(), "a page")
    failed = await embed_page(png(), "another page")
    embedded = await embed_page(png(), "the next page")

    assert (timed_out.vector, timed_out.call) == (None, None)
    assert (failed.vector, failed.call) == (None, None)
    assert embedded.vector == _page_vector(0.5, 0.25)


@pytest.mark.parametrize(
    "broken",
    [
        [0.5] * (VISUAL_EMBEDDING_DIMENSIONS - 1),
        [70000.0, *[0.0] * (VISUAL_EMBEDDING_DIMENSIONS - 1)],
    ],
    ids=["wrong-dimensions", "halfvec-overflow"],
)
async def test_a_page_vector_the_schema_cannot_store_leaves_the_page_unrankable(
    broken: list[float],
) -> None:
    """Problem 4 at the page adapter, and the magnitude case is the one that only exists here:
    `corpus_page_embeddings` is `halfvec`, whose ceiling is 65504, so a large-magnitude vector
    that a `vector` column would accept aborts a page's insert.

    The non-finite shapes are absent from this test: `VisualEmbeddingClient` already refuses a
    `NaN` or an infinity as a wire-contract violation one layer in
    (`tests/eulen/inference/test_visual_embedding.py`). What is left is what used to pass every
    check on the way in and then abort the write.

    The page is left without a vector — the degradation `VisualPageSource` already handles —
    and the call is still reported: the page was paid for either way.
    """
    import httpx2

    from tests.eulen.knowledge.ingestion.conftest import png

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "model": "vendor/visual-embedder",
                "data": [{"index": 0, "embedding": broken}],
                "usage": {"prompt_tokens": 812},
            },
        )

    embed_page = ingest.build_page_embedder(_visual(respond), "vendor/visual-embedder")
    assert embed_page is not None

    unrankable = await embed_page(png(), "a page")

    assert unrankable.vector is None
    assert unrankable.call is not None and unrankable.call.input_tokens == 812
