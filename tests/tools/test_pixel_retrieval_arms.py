"""`tools/pixel_retrieval.py`'s arms, caches, vectors and report, without a provider or a book.

The experiment's own docstring says it all: it drives the production pipeline, a scratch
database and a hosted visual embedder over a 6,000-page corpus. None of that can run in CI.
What *can* runs here — every path whose only external dependency is a seam the module already
exposes:

- `VisualClient` is handed an `httpx2.AsyncClient`, so its route is answered in-process in the
  provider's own wire shape (`tests/tools/recorded.py`'s approach, one vendor down).
- `page_vectors` renders a *real* two-page PDF — `born_digital_pdf` — through the same
  `render_pages` the pipeline uses, with a `VisualClient` over a recording transport.
- `extract` is handed a pipeline double, and the cache it writes is read back through the
  production `load_extraction`.
- The embedder cache, the metrics, the summary and the CLI are pure or nearly so.

What is proven is the harness — that a page is embedded once and reused, that the vector cache
is keyed by content, that the decision's inputs are the numbers the report states — never a
model's behaviour.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import numpy as np
import pytest
from PIL import Image

from eulen.inference.client import Embedding, Usage
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.models import EMBEDDING_DIMENSIONS
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, png
from tools import pixel_retrieval
from tools.pixel_retrieval import (
    EXIT_OK,
    EXIT_UNRUNNABLE,
    IMAGE_LONG_SIDE,
    PAGE_TEXT_CHARACTERS,
    Document,
    Query,
    Tally,
    VisualClient,
    cached_embedder,
    document_message,
    extract,
    jpeg,
    load_corpus,
    main,
    page_texts,
    page_vectors,
    query_message,
    run,
    score,
    summarise,
    text_rankings,
)

# ------------------------------------------------------------------- corpus and queries ---


def test_a_documents_uuid_is_stable_and_names_that_document() -> None:
    """The identifier the scratch database and the search results join on. A uuid5 of the
    doc_id, so a re-run writes the same document rather than a second copy of it."""
    document = _bare_document("book")

    assert document.uuid == uuid.uuid5(uuid.NAMESPACE_URL, "eulen-pixel-document:book")
    assert document.uuid == _bare_document("book").uuid


def test_a_query_belongs_to_the_half_of_the_corpus_it_came_from() -> None:
    assert _query("q", "d", source="vidore/vidore_v3_industrial").slice == "en-books"
    assert _query("q", "d", source="google-research-datasets/tydiqa").slice == "en-wiki"


def test_evidence_in_a_table_or_figure_is_not_prose() -> None:
    """The split the report groups by, because that is where PixelRAG's reported gain is."""
    assert _query("q", "d", evidence=("table",)).visual_evidence is True
    assert _query("q", "d", evidence=("text", "chart")).visual_evidence is True
    assert _query("q", "d", evidence=("text",)).visual_evidence is False


def test_a_manifest_becomes_the_documents_queries_and_manifest(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "name": "books-v1",
                "fingerprint": "abc",
                "documents": [
                    {
                        "id": "book",
                        "language": "en",
                        "title": "Book",
                        "kind": "book",
                        "pages": 2,
                        "pdf": "pdfs/book.pdf",
                        "sha256": "a" * 64,
                        "licence": "CC BY 4.0",
                    }
                ],
                "queries": [
                    {
                        "id": "q1",
                        "language": "en",
                        "text": "what?",
                        "evidence": ["table"],
                        "relevant": [{"document": "book", "page": 2, "grade": 2}],
                        "source": {"dataset": "vidore/vidore_v3_industrial"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    documents, queries, manifest = load_corpus(tmp_path)

    assert manifest["fingerprint"] == "abc"
    [document] = documents
    assert document.id == "book"
    assert document.pdf == tmp_path / "pdfs/book.pdf"
    assert document.pages == 2
    [query] = queries
    assert query.text == "what?"
    assert query.relevant == {("book", 2): 2}
    assert query.source == "vidore/vidore_v3_industrial"
    assert query.slice == "en-books"


def test_a_tally_accumulates_the_providers_own_counts() -> None:
    tally = Tally()

    tally.add(5)
    tally.add(7)

    assert (tally.calls, tally.tokens) == (2, 12)


# -------------------------------------------------------------------------- the extraction ---


class _Pipeline:
    """A pipeline double that counts what it was asked to parse."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    def extract(
        self, data: bytes, *, declared_mime: str, language: str | None = None, **kwargs: Any
    ) -> Any:
        self.calls.append((declared_mime, language))
        assert data
        return _extraction("page one")


def test_each_pdf_is_extracted_once_and_then_read_from_the_cache(tmp_path: Path) -> None:
    document = _document(tmp_path, pages=1)
    pipeline = _Pipeline()

    first = extract([document], tmp_path, pipeline)
    second = extract([document], tmp_path, pipeline)

    assert pipeline.calls == [("application/pdf", "en")]
    assert first["book"].document.engine == "docling"
    # The cache restores the production types the write and the visual arm read.
    assert second["book"].document.pages[0].blocks[0].text == "page one"
    assert second["book"].chunks[0].page == 1


def test_the_pages_own_text_is_what_the_pipeline_read_on_them() -> None:
    extraction = _extraction("first page", "", "third page")

    assert page_texts(extraction) == {1: "first page", 3: "third page"}


# ------------------------------------------------------------------------ the embedder cache ---


async def test_the_embedder_cache_stores_the_vectors_not_just_the_call(tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    async def embed(texts: Any) -> Embedded:
        calls.append(tuple(texts))
        return Embedded(
            vectors=tuple([float(index) for index in range(len(texts))] for _ in texts),
            calls=(),
        )

    cached = cached_embedder(tmp_path, embed)

    first = await cached(["a", "b"])
    again = await cached(["a", "b"])
    other = await cached(["c"])

    assert first.vectors == ([0.0, 1.0], [0.0, 1.0])
    assert again.vectors == first.vectors
    assert len(calls) == 2
    assert other.vectors == ([0.0],)


async def test_an_embedder_that_answers_nothing_stops_the_run(tmp_path: Path) -> None:
    """A lexical-only text arm is not the shipped pipeline, so the run stops rather than
    measuring something else."""

    async def embed(texts: Any) -> Embedded:
        return Embedded(vectors=None, calls=())

    with pytest.raises(RuntimeError, match="lexical-only"):
        await cached_embedder(tmp_path, embed)(["a"])


# ----------------------------------------------------------------------------- the visual arm ---


def test_a_page_becomes_a_bounded_jpeg_data_uri() -> None:
    uri = jpeg(png(2000, 120))

    assert uri.startswith("data:image/jpeg;base64,")
    picture = Image.open(io.BytesIO(base64.b64decode(uri.removeprefix("data:image/jpeg;base64,"))))
    assert picture.format == "JPEG"
    assert max(picture.size) <= IMAGE_LONG_SIDE


def test_a_document_message_is_the_image_and_the_pages_own_text() -> None:
    message = document_message("data:image/jpeg;base64,AAAA", "x" * (PAGE_TEXT_CHARACTERS + 10))

    assert message["role"] == "document"
    image, text = message["content"]
    assert image == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
    assert text == {"type": "text", "text": "x" * PAGE_TEXT_CHARACTERS}
    assert document_message("data:image/jpeg;base64,AAAA", None)["content"] == [image]


def test_a_query_message_carries_the_role_the_model_reads_it_as() -> None:
    """The model's template adds `document: `/`query: ` by role, so the role is not a
    detail — a `user` message gets neither prefix."""
    assert query_message("what is mitosis?") == {
        "role": "query",
        "content": [{"type": "text", "text": "what is mitosis?"}],
    }


class _Spend:
    """The run's spend recorder, reduced to what the visual client calls on it."""

    def __init__(self) -> None:
        self.recorded: list[Any] = []
        self.models: list[str | None] = []

    async def record(self, usage: Any, *, purpose: Any = None, model: str | None = None) -> bool:
        self.recorded.append(usage)
        self.models.append(model)
        return True


def _answer(vector: list[float], tokens: int = 4) -> dict[str, Any]:
    """The OpenAI-compatible route's answer: one indexed vector and the provider's usage."""
    return {
        "model": pixel_retrieval.VISUAL_MODEL,
        "object": "list",
        "data": [{"index": 0, "embedding": vector}],
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }


class _Route:
    """The visual route, answered in-process, recording every request and body."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[httpx2.Request] = []
        self.bodies: list[dict[str, Any]] = []

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        self.bodies.append(json.loads(request.content))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, int):
            return httpx2.Response(answer, text="refused by the route")
        return httpx2.Response(200, json=answer)

    def client(self, spend: Any) -> VisualClient:
        return VisualClient(
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.respond)),
            key="visual-recorded-key",
            spend=spend,
        )


async def test_a_page_is_embedded_as_a_passage_in_the_document_formulation() -> None:
    route = _Route(_answer([0.5, 0.25], 812))
    spend = _Spend()

    message = document_message("data:image/jpeg;base64,AAAA", "t")
    vector = await route.client(spend).embed(message)

    assert vector.dtype == np.float32
    assert list(vector) == [0.5, 0.25]
    assert spend.recorded[0].input_tokens == 812
    # Priced as the visual encoder it bought, at that model's catalogued rate.
    assert spend.models[0] == pixel_retrieval.VISUAL_MODEL
    [request] = route.requests
    assert str(request.url) == pixel_retrieval.VISUAL_ROUTE
    assert request.headers["Authorization"] == "Bearer visual-recorded-key"
    assert route.bodies[0] == {
        "model": pixel_retrieval.VISUAL_MODEL,
        "input": [{"content": message["content"]}],
        "input_type": "search_document",
        "dimensions": 2048,
        "encoding_format": "float",
    }


async def test_a_retryable_status_is_retried_and_a_rejection_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def instant(_seconds: float) -> None:
        """The backoff is real; waiting it out would only slow the test."""

    monkeypatch.setattr(asyncio, "sleep", instant)
    retried = _Route(503, _answer([0.1]))

    vector = await retried.client(_Spend()).embed(query_message("q"))

    assert list(vector) == [0.1]
    assert len(retried.requests) == 2

    rejected = _Route(400)
    with pytest.raises(RuntimeError, match="answered 400"):
        await rejected.client(_Spend()).embed(query_message("q"))
    assert len(rejected.requests) == 1


async def test_retries_exhausted_on_a_server_error_are_reported_with_the_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def instant(_seconds: float) -> None:
        """See above."""

    monkeypatch.setattr(asyncio, "sleep", instant)
    route = _Route(503)

    with pytest.raises(RuntimeError, match="answered 503"):
        await route.client(_Spend()).embed(query_message("q"))

    assert len(route.requests) == 4


async def test_every_page_is_rendered_and_embedded_through_the_variant_cache(
    tmp_path: Path,
) -> None:
    document = _document(tmp_path, pages=2)
    extraction = _extraction("page one", "page two")
    route = _Route(_answer([0.25, 0.5, 0.75, 1.0]))
    client = route.client(_Spend())

    vectors = await page_vectors(
        [document], {document.id: extraction}, tmp_path, client, with_text=False
    )

    assert sorted(vectors) == [(document.id, 1), (document.id, 2)]
    assert len(route.bodies) == 2
    for body in route.bodies:
        assert body["input_type"] == "search_document"
        [page] = body["input"]
        parts = page["content"]
        # Image-only: the pages' text is not sent in this variant.
        assert [part["type"] for part in parts] == ["image_url"]

    # A second call reads the cache: the route is not asked again.
    embedded = len(route.requests)
    again = await page_vectors(
        [document], {document.id: extraction}, tmp_path, client, with_text=False
    )

    assert sorted(again) == [(document.id, 1), (document.id, 2)]
    assert len(route.requests) == embedded


async def test_the_text_arm_sends_the_pages_own_text_beside_the_image(tmp_path: Path) -> None:
    document = _document(tmp_path, pages=1)
    extraction = _extraction("the page's own OCR text")
    route = _Route(_answer([1.0, 0.0]))

    await page_vectors(
        [document], {document.id: extraction}, tmp_path, route.client(_Spend()), with_text=True
    )

    [parts] = [body["input"][0]["content"] for body in route.bodies]
    assert parts[1] == {"type": "text", "text": "the page's own OCR text"}


# --------------------------------------------------------------------------- the text arm ---

TEXT = "photosynthesis converts light into chemical energy"


class _Inference:
    """The text embedder's provider, answered in-process with deterministic vectors.

    `is_configured` is what `corpus.build_embedder` reads to decide the arm exists at all, and
    `embed` is the one call both the ingestor's chunk vectors and the query vector go through.
    """

    is_configured = True

    def __init__(self, **kwargs: Any) -> None:
        self.requests: list[tuple[str, ...]] = []
        self.closed = False

    async def embed(self, texts: Any, *, model: str, dimensions: int | None = None) -> Embedding:
        self.requests.append(tuple(texts))
        return Embedding(
            vectors=tuple(_one_hot(text) for text in texts),
            usage=Usage(
                input_tokens=sum(len(text.split()) for text in texts),
                cached_input_tokens=0,
                output_tokens=0,
                model_served=model,
            ),
            model_requested=model,
        )

    async def aclose(self) -> None:
        self.closed = True


def _one_hot(text: str) -> list[float]:
    """A one-hot of the text's digest at `EMBEDDING_DIMENSIONS`, the dimension
    `corpus_chunk_embeddings.embedding` stores. Identical text gives an identical vector, so
    a query that repeats a chunk ranks that chunk first."""
    vector = [0.0] * EMBEDDING_DIMENSIONS
    index = int(hashlib.sha256(text.encode("utf-8")).hexdigest(), 16) % EMBEDDING_DIMENSIONS
    vector[index] = 1.0
    return vector


def _embeddings_route(request: httpx2.Request) -> httpx2.Response:
    """The OpenAI-compatible embeddings route, answering each input with its one-hot, in the
    provider's own response shape including the `usage` block the arm's hook reads."""
    body = json.loads(request.content)
    inputs = list(body["input"])
    tokens = 7 * len(inputs)
    return httpx2.Response(
        200,
        json={
            "object": "list",
            "data": [
                {"object": "embedding", "index": index, "embedding": _one_hot(text)}
                for index, text in enumerate(inputs)
            ],
            "model": body.get("model", "recorded-embedder"),
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        },
    )


def _recorded_client(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> type[httpx2.AsyncClient]:
    """An `httpx2.AsyncClient` subclass whose default transport is `handler`.

    **A subclass rather than a factory function, and the distinction is load-bearing.** The
    provider's SDK asserts `isinstance(http_client, httpx2.AsyncClient)` before it sends
    anything, so replacing the class with a function makes `AsyncOpenAI` raise `TypeError`
    — and replacing it with a subclass keeps the caller's own `event_hooks`, which is the
    hook under test.
    """

    class Recorded(httpx2.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", httpx2.MockTransport(handler))
            super().__init__(*args, **kwargs)

    return Recorded


def _install_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the inference client's own `http_client` — the seam §29.3's recorded fixtures
    reach it through — with an in-process route, keeping the caller's event hooks."""
    monkeypatch.setattr(httpx2, "AsyncClient", _recorded_client(_embeddings_route))


async def test_the_text_arm_indexes_the_corpus_through_the_batch_write_and_ranks_it(
    database_settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The harness the whole experiment rests on: the production pipeline's own write into a
    scratch database, then the rung a turn consults — as `tests/tools/product_path.py` drives
    the turn path. Real Postgres and the real inference client, as §29.3 requires; only its
    route answers in-process, so the arm's own token hook fires on a real response."""
    settings = database_settings.model_copy(
        update={
            "inference_base_url": "https://inference.recorded/v1",
            "inference_model": "recorded-chat",
            "inference_api_key": "recorded-embedding-key",
            "model_gateway_base_url": "https://inference.recorded/v1",
            "model_gateway_api_key": "recorded-gateway-key",
            "embedding_model": "recorded-embedder",
            "retrieval_reranker_model": None,
        }
    )
    _install_embeddings(monkeypatch)
    document = _document(tmp_path, pages=1)
    query = Query(
        id="q1",
        language="en",
        text=TEXT,
        evidence=("text",),
        relevant={("book", 1): 1},
        source="vidore/vidore_v3_industrial",
    )
    tally = Tally()

    full, product = await text_rankings(
        [document],
        [query],
        {document.id: _extraction(TEXT)},
        tmp_path,
        settings,
        tally,
        _Spend(),
        object(),
    )

    assert full["q1"] == [("book", 1)]
    assert product["q1"] == [("book", 1)]
    # Provider-reported tokens, read from `usage` by the response hook — not estimated.
    assert tally.calls >= 1
    assert tally.tokens >= 7


async def test_a_text_arm_with_no_configured_embedder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§32.44's posture applied to the arm itself: no embedding model, no text arm — and the
    run stops rather than measuring a lexical-only stand-in that is not the shipped pipeline."""
    from config import Environment, load_settings
    from eulen.inference import client as inference_client

    class _Absent:
        is_configured = False

    monkeypatch.setattr(inference_client, "InferenceClient", lambda **kwargs: _Absent())
    settings = load_settings(Environment.TEST).model_copy(update={"embedding_model": "x"})

    with pytest.raises(RuntimeError, match="EMBEDDING_MODEL is not configured"):
        await text_rankings([], [], {}, tmp_path, settings, Tally(), _Spend(), object())


# ------------------------------------------------------------------------------- the report ---


def test_every_metric_the_decision_reads_is_computed() -> None:
    row = score([("d1", 1), ("d1", 2)], _query("q", "d1"))

    assert set(row) == {"recall@1", "recall@5", "recall@10", "ndcg@10"}
    assert row["recall@1"] == 1.0
    assert row["ndcg@10"] == 1.0


def test_the_summary_carries_each_arms_interval_and_its_difference_from_text() -> None:
    queries = [_query("q1", "d1"), _query("q2", "d2")]
    rows = {
        "text": {"q1": {"ndcg@10": 0.0}, "q2": {"ndcg@10": 0.0}},
        "visual": {"q1": {"ndcg@10": 1.0}, "q2": {"ndcg@10": 1.0}},
    }

    summary = summarise(rows, queries)

    assert summary["queries"] == 2
    assert summary["documents"] == 2
    assert summary["text"]["ndcg@10"]["mean"] == 0.0
    assert summary["visual"]["ndcg@10"]["mean"] == 1.0
    assert summary["visual"]["ndcg@10"]["minus_text"]["mean"] == 1.0
    assert summary["visual"]["ndcg@10"]["minus_text"]["significant"] is True
    # The baseline has nothing to be compared against, so it carries no `minus_text`.
    assert "minus_text" not in summary["text"]["ndcg@10"]


# ------------------------------------------------------------------------------- the entry ---


class _Stream:
    """§25.2's cost-ledger stream, unconfigured: a run against an unconfigured sink is the
    ordinary case, and `DevelopmentSpend` still reports what it would have recorded."""

    is_configured = False

    def __init__(self) -> None:
        self.events: list[Any] = []

    async def record(self, event: Any) -> bool:
        self.events.append(event)
        return False


def _corpus(directory_root: Path) -> Path:
    """A one-document, one-query corpus on disk, in the manifest's own shape."""
    directory = directory_root / "books-v1"
    pdfs = directory / "pdfs"
    pdfs.mkdir(parents=True)
    (pdfs / "book.pdf").write_bytes(born_digital_pdf([TEXT], pages=2))
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "name": "books-v1",
                "fingerprint": "0" * 16,
                "documents": [
                    {
                        "id": "book",
                        "language": "en",
                        "title": "Book",
                        "kind": "book",
                        "pages": 2,
                        "pdf": "pdfs/book.pdf",
                        "sha256": "a" * 64,
                        "licence": "CC BY 4.0",
                    }
                ],
                "queries": [
                    {
                        "id": "q1",
                        "language": "en",
                        "text": TEXT,
                        "evidence": ["text"],
                        "relevant": [{"document": "book", "page": 1, "grade": 1}],
                        "source": {"dataset": "vidore/vidore_v3_industrial"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return directory


def _visual_answer(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=_answer([0.1, 0.2, 0.3, 0.4], 3))


def _install_run(monkeypatch: pytest.MonkeyPatch, settings: Any, inference: _Inference) -> None:
    """Answer every external seam `run` reaches: the settings, the ingestion runtime, the
    spend stream, the embedding provider and the visual route."""
    from types import SimpleNamespace

    import config
    from eulen.accounts.events import tinybird
    from eulen.inference import client as inference_client
    from eulen.knowledge.ingestion import runtime as ingestion_runtime

    monkeypatch.setattr(config, "load_settings", lambda environment: settings)
    monkeypatch.setattr(
        ingestion_runtime,
        "build_ingestion_runtime",
        lambda settings, client: SimpleNamespace(pipeline=_Pipeline()),
    )
    monkeypatch.setattr(tinybird, "build_cost_ledger_stream", lambda settings, client: _Stream())
    monkeypatch.setattr(inference_client, "InferenceClient", lambda **kwargs: inference)
    monkeypatch.setattr(httpx2, "AsyncClient", _recorded_client(_visual_answer))


async def test_a_run_reports_what_it_measured(
    database_settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole experiment, with only the provider and the browser absent: a real corpus on
    disk, the production write into a scratch database, a real PDF rendered and embedded, the
    arms fused and scored, and the pre-registered decision applied to what came out."""
    from pydantic import SecretStr

    settings = database_settings.model_copy(
        update={
            "inference_api_key": SecretStr("recorded-key"),
            "model_gateway_base_url": "https://openrouter.ai/api/v1",
            "model_gateway_api_key": "recorded-gateway-key",
            "embedding_model": "recorded-embedder",
            "retrieval_reranker_model": None,
            # One short page against itself: the floor is sized for real passages, and a text
            # arm that returned nothing would now, rightly, stop the run.
            "retrieval_relevance_floor": 0.0,
        }
    )
    inference = _Inference()
    _install_run(monkeypatch, settings, inference)

    status, report = await run(_corpus(tmp_path))

    assert status == EXIT_OK
    assert report["corpus"]["name"] == "books-v1"
    assert report["corpus"]["documents"] == 1
    assert report["corpus"]["pages"] == 2
    assert report["corpus"]["queries"] == {"en-books": 1}
    assert report["text_arm"]["chunks"] >= 1
    assert set(report["summary"]["pooled"]) >= {
        "text",
        "visual",
        "visual+text",
        "fusion",
        "fusion+text",
    }
    assert report["summary"]["pooled"]["queries"] == 1
    assert report["decision"]["outcome"] in {"adopt", "do_not_adopt"}
    # Unconfigured sink, recorded rather than dropped: §32.72's obligation.
    assert report["spend"]["ledger"]["recorded_to_stream"] is False
    assert report["spend"]["visual_embedding_calls"] >= 1
    assert inference.requests


def _without_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `run` load settings that name none of the three things it needs."""
    import config
    from config import Environment, load_settings

    blank = load_settings(Environment.TEST).model_copy(
        update={"database_url": None, "inference_api_key": None, "embedding_model": None}
    )
    monkeypatch.setattr(config, "load_settings", lambda environment: blank)


def test_a_run_without_the_settings_it_needs_is_unrunnable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_settings(monkeypatch)

    status, report = asyncio.run(run(tmp_path))

    assert status == EXIT_UNRUNNABLE
    assert "required" in report["error"]


def test_the_entry_point_writes_the_report_beside_the_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_settings(monkeypatch)

    code = main(["--corpus", str(tmp_path)])

    assert code == EXIT_UNRUNNABLE
    written = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert "required" in written["error"]


def test_the_entry_point_writes_where_it_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_settings(monkeypatch)
    out = tmp_path / "elsewhere.json"

    code = main(["--corpus", str(tmp_path), "--out", str(out)])

    assert code == EXIT_UNRUNNABLE
    assert json.loads(out.read_text(encoding="utf-8"))["error"]


# ------------------------------------------------------------------------------ fixtures ---


PAGE_LINES = ["Photosynthesis converts light into chemical energy."]


def _bare_document(doc_id: str, *, pdf: Path | None = None, pages: int = 1) -> Document:
    return Document(
        id=doc_id,
        language="en",
        title="General Biology",
        kind="book",
        pdf=pdf if pdf is not None else Path(f"{doc_id}.pdf"),
        sha256="a" * 64,
        pages=pages,
    )


def _document(directory: Path, *, doc_id: str = "book", pages: int = 1) -> Document:
    """A real, readable PDF, so `extract` and `page_vectors` render genuine bytes."""
    directory.mkdir(parents=True, exist_ok=True)
    pdf = directory / f"{doc_id}.pdf"
    pdf.write_bytes(born_digital_pdf(PAGE_LINES, pages=pages))
    return _bare_document(doc_id, pdf=pdf, pages=pages)


def _query(
    query_id: str,
    document: str,
    *,
    evidence: tuple[str, ...] = ("text",),
    source: str = "vidore/vidore_v3_industrial",
) -> Query:
    return Query(
        id=query_id,
        language="en",
        text="what?",
        evidence=evidence,
        relevant={(document, 1): 1},
        source=source,
    )


def _extraction(*texts: str) -> Any:
    """A real `Extraction`, so the cache round-trip and the page-text read see production
    types rather than a shape invented for a test."""
    from eulen.knowledge.geometry import Rect
    from eulen.knowledge.ingestion import registry
    from eulen.knowledge.ingestion.chunking import Chunk
    from eulen.knowledge.ingestion.parsers import ParsedBlock, ParsedDocument, ParsedPage
    from eulen.knowledge.ingestion.pipeline import Extraction

    entry = registry.by_mime("application/pdf")
    assert entry is not None
    pages = tuple(
        ParsedPage(
            number=index,
            confidence=0.97,
            blocks=(ParsedBlock(text=text),) if text else (),
        )
        for index, text in enumerate(texts, start=1)
    )
    chunks = tuple(
        Chunk(
            text=text,
            order_index=index,
            page=index + 1,
            bbox=Rect(top=0.1, left=0.2, width=0.3, height=0.4),
            quality_flags=(),
        )
        for index, text in enumerate(texts)
        if text
    )
    return Extraction(
        document=ParsedDocument(
            pages=pages, engine="docling", born_digital=True, page_count=len(texts)
        ),
        chunks=chunks,
        entry=entry,
        source=b"",
        ocr_pages=(),
    )
