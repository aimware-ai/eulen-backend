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
from eulen.knowledge import ingest
from eulen.knowledge.ingestion.batch import BatchReport, DocumentOutcome
from tests.eulen.inference.conftest import CONTEXT_WINDOW, OUTPUT_CAPS


@pytest.fixture
def settings() -> AppSettings:
    return load_settings(Environment.TEST)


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

    assert ingest.build_embedder(client, None) is None
    assert ingest.build_embedder(client, "bge-m3") is None


async def test_an_unreachable_provider_degrades_to_no_vectors(
    settings: AppSettings,
) -> None:
    """`None` rather than a raise, so the absence is a value the ingestor branches on instead
    of an exception every call site has to catch."""
    import httpx

    def refuse(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=1.0,
        max_retries=0,
        attachment_byte_budget=1024,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
    )
    embed = ingest.build_embedder(client, "bge-m3")
    assert embed is not None

    embedded = await embed(("a chunk of a textbook",))
    assert embedded.vectors is None
    assert embedded.calls == ()  # nothing answered, so nothing was billed


async def test_a_reachable_provider_returns_vectors() -> None:
    """The ordinary path: §18.9 Group C's corpus embedding, batched per document."""
    import httpx

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1, 0.2]},
                    {"object": "embedding", "index": 1, "embedding": [0.3, 0.4]},
                ],
                "model": "bge-m3",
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
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    embed = ingest.build_embedder(client, "bge-m3")
    assert embed is not None

    embedded = await embed(("first chunk", "second chunk"))

    assert embedded.vectors == ([0.1, 0.2], [0.3, 0.4])
    # The call the provider billed, reported so whoever caused it can be charged (§18.9).
    [call] = embedded.calls
    assert call.input_tokens == 4
    assert call.model_served == "bge-m3"


def _route(*, limit: int, short_by: int = 0, seen: list[int] | None = None) -> InferenceClient:
    """A provider that refuses more than `limit` inputs per request, as the real route does
    above 1,024, and answers each input with a vector naming the input it came from."""
    import json

    import httpx

    def answer(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        if seen is not None:
            seen.append(len(texts))
        if len(texts) > limit:
            return httpx.Response(422, json={"detail": "too many inputs"})
        data = [
            {"object": "embedding", "index": i, "embedding": [float(text.split()[-1])]}
            for i, text in enumerate(texts[: len(texts) - short_by])
        ]
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": data,
                "model": "bge-m3",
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
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )


async def test_a_textbook_larger_than_one_request_still_gets_every_vector() -> None:
    """**The defect this bound fixes.** The route refuses more than 1,024 inputs, and a
    textbook is thousands of chunks: sent whole, the refusal became `None` and the book was
    indexed lexically only. Batched, every chunk gets its own vector, in order."""
    seen: list[int] = []
    embed = ingest.build_embedder(_route(limit=1024, seen=seen), "bge-m3")
    assert embed is not None
    chunks = tuple(f"chunk {i}" for i in range(2_600))

    embedded = await embed(chunks)

    assert embedded.vectors is not None
    assert [vector[0] for vector in embedded.vectors] == [float(i) for i in range(2_600)]
    assert max(seen) <= ingest.EMBEDDING_BATCH
    assert sum(seen) == 2_600
    assert len(embedded.calls) == len(seen)


async def test_a_reply_short_of_vectors_embeds_nothing() -> None:
    """Callers zip vectors onto chunks; a short reply would shift every later vector onto
    the wrong chunk, which is worse than having none."""
    embed = ingest.build_embedder(_route(limit=1024, short_by=1), "bge-m3")
    assert embed is not None

    embedded = await embed(tuple(f"chunk {i}" for i in range(10)))
    assert embedded.vectors is None
    # The provider answered, so the call was billed and is still reported.
    assert len(embedded.calls) == 1


async def test_one_refused_batch_embeds_nothing_rather_than_half_a_document() -> None:
    """All or nothing: a half-embedded book would rank its embedded chunks above its own
    unembedded ones on the vector arm."""
    embed = ingest.build_embedder(_route(limit=ingest.EMBEDDING_BATCH - 1), "bge-m3")
    assert embed is not None

    embedded = await embed(tuple(f"chunk {i}" for i in range(ingest.EMBEDDING_BATCH + 5)))
    assert embedded.vectors is None
    assert embedded.calls == ()


def _credential() -> Any:
    from eulen.inference.client import CredentialReference

    return CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: "k" * 32)


# ------------------------------------------------------------ the page embedder ---


def _visual(
    respond: Any,
    *,
    model: str | None = "vendor/visual-embedder",
    base_url: str = "https://visual.recorded/v1/inference",
) -> Any:
    import httpx2

    from eulen.inference.client import CredentialReference
    from eulen.inference.visual_embedding import VisualEmbeddingClient

    return VisualEmbeddingClient(
        base_url=base_url,
        model=model,
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: "k" * 32),
        timeout_seconds=5.0,
        max_retries=0,
        image_long_side=64,
        jpeg_quality=80,
        page_text_characters=10,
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
        httpx2.Response(200, json={"embeddings": [[0.5, 0.25]], "input_tokens": 812}),
        httpx2.Response(400),
    ]

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return answers.pop(0)

    embed_page = ingest.build_page_embedder(_visual(respond), "vendor/visual-embedder")
    assert embed_page is not None

    embedded = await embed_page(png(), "a page")
    refused = await embed_page(png(), None)

    assert embedded.vector == [0.5, 0.25]
    assert embedded.call is not None and embedded.call.input_tokens == 812
    assert (refused.vector, refused.call) == (None, None)


async def test_the_live_provider_refusal_leaves_a_page_unrankable_and_uncharged() -> None:
    """The refusal DeepInfra returned for every page image in runs 38653681585 and
    38657402822, replayed through the production route: the page gets no vector, no
    call is charged, the request was the passage-role image the vendor documents, and
    the run's later pages are not sent to a route that refuses images."""
    import json

    import httpx2

    from tests.eulen.knowledge.ingestion.conftest import png

    sent: list[dict[str, Any]] = []
    refusal = {
        "error": {
            "message": "Model nvidia/llama-nemotron-embed-vl-1b-v2 does not accept image input",
            "type": "invalid_request_error",
            "param": "messages",
            "code": None,
        }
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(405, json=refusal)

    model = "nvidia/llama-nemotron-embed-vl-1b-v2"
    embed_page = ingest.build_page_embedder(
        _visual(respond, model=model, base_url="https://api.deepinfra.com/v1/inference"), model
    )
    assert embed_page is not None

    refused = await embed_page(png(), "a page")
    not_sent = await embed_page(png(), "the next page")

    assert (refused.vector, refused.call) == (None, None)
    assert (not_sent.vector, not_sent.call) == (None, None)
    # The model refuses images, not this page: the run stops sending them after the first.
    [body] = sent
    assert body["input_type"] == "passage"
    assert [part["type"] for part in body["input"][0]] == ["image_url", "text"]


async def test_a_page_specific_refusal_does_not_stop_the_runs_other_pages() -> None:
    import httpx2

    from tests.eulen.knowledge.ingestion.conftest import png

    answers = [
        httpx2.Response(400, json={"error": {"message": "image too large"}}),
        httpx2.Response(200, json={"embeddings": [[0.5, 0.25]], "input_tokens": 812}),
    ]

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return answers.pop(0)

    embed_page = ingest.build_page_embedder(_visual(respond), "vendor/visual-embedder")
    assert embed_page is not None

    refused = await embed_page(png(), "an oversized page")
    embedded = await embed_page(png(), "the next page")

    assert (refused.vector, refused.call) == (None, None)
    assert embedded.vector == [0.5, 0.25]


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
        httpx2.Response(200, json={"embeddings": [[0.5, 0.25]], "input_tokens": 812}),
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
    assert embedded.vector == [0.5, 0.25]
    assert embedded.call is not None
    assert embedded.call.input_tokens == 812
