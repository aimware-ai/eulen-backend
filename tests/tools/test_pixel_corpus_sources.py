"""The corpus builder's dataset, PDF and browser paths, with the sources faked in-process.

`tools/pixel_corpus.py` reads two external sources — ViDoRe V3 and TyDi QA on the Hugging Face
Hub — and prints Wikipedia articles through headless Chrome. None of that belongs in CI: the
shards run to gigabytes, the PDFs are licence-encumbered downloads, and a browser is a system
dependency. What *does* belong in CI is every decision the builder makes about what those
sources publish, because a corpus that is quietly wrong still produces a table that looks like
evidence.

So each test here holds the source fixed and animates the code under it:

- The Hub is a fake `HfApi`/`HfFileSystem`/`hf_hub_download`; the parquet it serves is written
  by `pyarrow` in the test, in the exact schema each config publishes.
- The PDFs are real files built by `tests/eulen/knowledge/ingestion/conftest.py`'s
  `born_digital_pdf`, so `pypdfium2` reads a genuine page count and text layer.
- Wikipedia's API is answered in-process by an `httpx.MockTransport`, and the printer is a fake
  browser that writes a real PDF — no network, no Chrome.

What is proven is the harness — that a page label points at the page a reader counts, that a
query the arms were never meant to be scored on is dropped whole, that an article which cannot
be rendered is recorded rather than fatal — never a vendor's behaviour.
"""

from __future__ import annotations

import collections
import hashlib
import io
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf
from tools import pixel_corpus
from tools.pixel_corpus import (
    EXIT_OK,
    EXIT_UNRUNNABLE,
    MANIFEST_FILE,
    PDF_DIRECTORY,
    SNAPSHOT_CANDIDATES,
    Document,
    Query,
    Question,
    Relevant,
    VidoreDocument,
    _article,
    _batches,
    _cached,
    _commit,
    _page_count,
    _page_keys,
    _parquet,
    _print,
    _read,
    _revision,
    _run_wikipedia,
    _selection,
    _stage,
    _vidore_part,
    build,
    build_vidore,
    build_wikipedia,
    fingerprint,
    main,
    sha256_of,
    tydi_articles,
    word_keys,
)

LINE = "Photosynthesis converts light energy into chemical energy stored as carbohydrate."
PASSAGE = "Photosynthesis converts light energy into chemical energy"
ANSWER = "chemical energy"

TYDI_URL = "https://en.wikipedia.org/wiki/Photosynthesis"


# ---------------------------------------------------------------------- the Hub fakes ---


def _hub_install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    revision: str | None = "rev-1",
    files: tuple[str, ...] = (),
    objects: dict[str, bytes] | None = None,
    downloads: dict[str, Path] | None = None,
) -> None:
    """Point every Hugging Face Hub read at in-memory objects.

    `files` are the names `list_repo_files` reports (relative to the repository root), and
    `objects` maps the `datasets/<repo>@<rev>/<name>` paths the builder then opens.
    """
    import huggingface_hub

    store = objects if objects is not None else {}
    downloaded = downloads if downloads is not None else {}

    class _Api:
        def dataset_info(self, repository: str) -> Any:
            return SimpleNamespace(sha=revision)

        def list_repo_files(
            self, repository: str, *, repo_type: str | None = None, revision: str | None = None
        ) -> list[str]:
            return list(files)

    class _Filesystem:
        def open(self, path: str, mode: str = "rb") -> Any:
            return io.BytesIO(store[path])

    def download(repository: str, filename: str, *, repo_type: str, revision: str) -> str:
        return str(downloaded[filename])

    monkeypatch.setattr(huggingface_hub, "HfApi", _Api)
    monkeypatch.setattr(huggingface_hub, "HfFileSystem", _Filesystem)
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)


def _parquet_bytes(rows: list[dict[str, Any]], fields: list[tuple[str, Any]]) -> bytes:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.Table.from_pylist(rows, schema=pa.schema(fields))
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return buffer.getvalue()


# --------------------------------------------------------------------------- helpers ---


def test_the_digest_is_of_the_file_the_manifest_names(tmp_path: Path) -> None:
    path = tmp_path / "doc.pdf"
    payload = b"%PDF-1.7 the bytes of a document"
    path.write_bytes(payload)

    assert sha256_of(path) == hashlib.sha256(payload).hexdigest()


def test_a_page_count_comes_from_the_pdf_itself_not_the_metadata(tmp_path: Path) -> None:
    path = tmp_path / "doc.pdf"
    path.write_bytes(born_digital_pdf([LINE], pages=3))

    assert _page_count(path) == 3


def test_page_keys_are_read_from_the_printed_text_layer(tmp_path: Path) -> None:
    path = tmp_path / "doc.pdf"
    path.write_bytes(born_digital_pdf([LINE], pages=2))

    keys = _page_keys(path)

    assert len(keys) == 2
    assert set(word_keys(LINE)) <= set(keys[0])


# ------------------------------------------------------------------------- the Hub read ---


def test_a_repository_is_pinned_to_the_commit_it_is_read_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _hub_install(monkeypatch, revision="abc123")

    assert _commit("vidore/vidore_v3_industrial") == "abc123"


def test_a_repository_with_no_commit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _hub_install(monkeypatch, revision=None)

    with pytest.raises(LookupError, match="no commit to pin to"):
        _commit("vidore/vidore_v3_industrial")


def test_only_parquet_under_the_prefix_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    _hub_install(
        monkeypatch,
        files=(
            "documents_metadata/a.parquet",
            "documents_metadata/README.md",
            "corpus/b.parquet",
        ),
    )

    paths = _parquet(object(), "vidore/vidore_v3_industrial", "rev-1", "documents_metadata/")

    assert paths == ["datasets/vidore/vidore_v3_industrial@rev-1/documents_metadata/a.parquet"]


def test_rows_are_read_as_plain_dicts_projected_to_the_columns_asked_for() -> None:
    payload = _parquet_bytes(
        [{"corpus_id": 10, "doc_id": "D", "page_number_in_doc": 0}],
        [
            ("corpus_id", _int64()),
            ("doc_id", _string()),
            ("page_number_in_doc", _int64()),
        ],
    )
    filesystem = _FakeFilesystem({"p": payload})

    rows = _read(filesystem, ["p"], columns=("corpus_id", "doc_id"))

    assert rows == [{"corpus_id": 10, "doc_id": "D"}]
    assert _read(filesystem, ["p"]) == [{"corpus_id": 10, "doc_id": "D", "page_number_in_doc": 0}]


def test_a_shard_is_streamed_in_batches_rather_than_read_whole() -> None:
    payload = _parquet_bytes([{"n": number} for number in range(5)], [("n", _int64())])
    filesystem = _FakeFilesystem({"p": payload})

    batches = list(_batches(filesystem, "p", ("n",), size=2))

    assert [batch.num_rows for batch in batches] == [2, 2, 1]


def _string() -> Any:
    import pyarrow as pa

    return pa.string()


def _int64() -> Any:
    import pyarrow as pa

    return pa.int64()


class _FakeFilesystem:
    """Just enough of `HfFileSystem` for `_read` and `_batches`: `open` over bytes."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def open(self, path: str, mode: str = "rb") -> Any:
        return io.BytesIO(self.objects[path])


# --------------------------------------------------------------------- the English half ---


def _vidore_hub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    subset: str = "industrial",
    doc_id: str = "TO_1-1A-9",
    file_name: str = "manual.pdf",
    page_number: int,
    pages: int,
    query_generator: str = "human",
    source: Path | None = None,
) -> None:
    repository = f"vidore/vidore_v3_{subset}"
    revision = "rev-1"
    metadata = [
        {
            "doc_id": doc_id,
            "file_name": file_name,
            "url": f"https://example.invalid/{file_name}",
            "page_number": page_number,
            "doc_type": "book",
            "license": "CC BY 4.0",
        }
    ]
    corpus = [
        {"corpus_id": 10 + index, "doc_id": doc_id, "page_number_in_doc": index}
        for index in range(pages)
    ]
    queries = [
        {
            "query_id": "q1",
            "query": "what is the torque limit?",
            "language": "english",
            "query_generator": query_generator,
            "content_type": ["text"],
        }
    ]
    qrels = [{"query_id": "q1", "corpus_id": 10, "score": 1}]

    objects = {
        f"datasets/{repository}@{revision}/documents_metadata/x.parquet": _parquet_bytes(
            metadata,
            [
                ("doc_id", _string()),
                ("file_name", _string()),
                ("url", _string()),
                ("page_number", _int64()),
                ("doc_type", _string()),
                ("license", _string()),
            ],
        ),
        f"datasets/{repository}@{revision}/corpus/x.parquet": _parquet_bytes(
            corpus,
            [("corpus_id", _int64()), ("doc_id", _string()), ("page_number_in_doc", _int64())],
        ),
        f"datasets/{repository}@{revision}/queries/x.parquet": _parquet_bytes(
            queries,
            [
                ("query_id", _string()),
                ("query", _string()),
                ("language", _string()),
                ("query_generator", _string()),
                ("content_type", _list_of_string()),
            ],
        ),
        f"datasets/{repository}@{revision}/qrels/x.parquet": _parquet_bytes(
            qrels,
            [("query_id", _string()), ("corpus_id", _int64()), ("score", _int64())],
        ),
    }
    _hub_install(
        monkeypatch,
        revision=revision,
        files=(
            "documents_metadata/x.parquet",
            "corpus/x.parquet",
            "queries/x.parquet",
            "qrels/x.parquet",
        ),
        objects=objects,
        downloads={f"pdfs/{file_name}": source} if source is not None else None,
    )


def _list_of_string() -> Any:
    import pyarrow as pa

    return pa.list_(pa.string())


def test_a_subset_becomes_documents_and_only_human_written_queries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    source = tmp_path / "downloaded.pdf"
    source.write_bytes(born_digital_pdf([LINE], pages=2))
    _vidore_hub(monkeypatch, page_number=2, pages=2, source=source)

    documents, queries, provenance = build_vidore("industrial", ["TO_1-1A-9"], pdfs)

    [document] = documents
    assert document.id == "TO_1-1A-9"
    assert document.pages == 2
    assert document.kind == "book"
    assert document.licence == "CC BY 4.0"
    assert document.sha256 == sha256_of(source)
    assert document.pdf == f"{PDF_DIRECTORY}/TO_1-1A-9.pdf"
    assert (pdfs / "TO_1-1A-9.pdf").read_bytes() == source.read_bytes()

    [query] = queries
    assert query.text == "what is the torque limit?"
    assert query.language == "en"
    assert [(r.page, r.grade) for r in query.relevant] == [(1, 1)]
    assert query.source["dataset"] == "vidore/vidore_v3_industrial"

    assert provenance["kept"] == 1
    assert provenance["dropped"] == {}


def test_a_model_written_query_is_dropped_and_counted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """§32.45's synthesised-gold-set failure: a query derived from a page's own text is
    lexical by construction and would decide the comparison before it was run."""
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    source = tmp_path / "downloaded.pdf"
    source.write_bytes(born_digital_pdf([LINE], pages=1))
    _vidore_hub(monkeypatch, page_number=1, pages=1, query_generator="sdg", source=source)

    documents, queries, provenance = build_vidore("industrial", ["TO_1-1A-9"], pdfs)

    assert len(documents) == 1
    assert queries == []
    assert provenance["dropped"] == {"not_human_written": 1}
    assert provenance["kept"] == 0


def test_a_pdf_whose_pages_disagree_with_its_labels_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The failure the check exists for: a PDF, its metadata and its corpus rows that do not
    agree would label every question against the wrong page, and nothing downstream would
    raise."""
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    source = tmp_path / "downloaded.pdf"
    source.write_bytes(born_digital_pdf([LINE], pages=2))
    _vidore_hub(monkeypatch, page_number=3, pages=2, source=source)

    with pytest.raises(ValueError, match="wrong pages"):
        build_vidore("industrial", ["TO_1-1A-9"], pdfs)


# ---------------------------------------------------------------------- the Arabic half ---


def _tydi_fields() -> list[tuple[str, Any]]:
    import pyarrow as pa

    return [
        ("language", pa.string()),
        ("document_url", pa.string()),
        (
            "annotations",
            pa.struct(
                [
                    pa.field("passage_answer_candidate_index", pa.list_(pa.int64())),
                    pa.field("minimal_answers_start_byte", pa.list_(pa.int64())),
                    pa.field("minimal_answers_end_byte", pa.list_(pa.int64())),
                ]
            ),
        ),
        ("document_plaintext", pa.string()),
        ("question_text", pa.string()),
        (
            "passage_answer_candidates",
            pa.struct(
                [
                    pa.field("plaintext_start_byte", pa.list_(pa.int64())),
                    pa.field("plaintext_end_byte", pa.list_(pa.int64())),
                ]
            ),
        ),
    ]


FILLER = "chloroplast thylakoid stroma adenosine triphosphate beacon " * 500
"""About thirty thousand characters, so an article clears the ten-page floor."""


def _long_plaintext() -> str:
    return f"Preface. {FILLER} {PASSAGE}. {FILLER}"


def _tydi_row(
    *,
    url: str = TYDI_URL,
    plaintext: str,
    question: str = "Where does the light reaction happen?",
    answer: str = PASSAGE,
    answerable: bool = True,
    language: str = "english",
) -> dict[str, Any]:
    start = plaintext.encode().index(answer.encode())
    end = start + len(answer.encode())
    return {
        "language": language,
        "document_url": url,
        "annotations": {
            "passage_answer_candidate_index": [0 if answerable else -1],
            "minimal_answers_start_byte": [start],
            "minimal_answers_end_byte": [end],
        },
        "document_plaintext": plaintext,
        "question_text": question,
        "passage_answer_candidates": {
            "plaintext_start_byte": [start],
            "plaintext_end_byte": [end],
        },
    }


def _tydi_hub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    train: list[dict[str, Any]] | None = None,
    validation: list[dict[str, Any]] | None = None,
) -> None:
    repository = "google-research-datasets/tydiqa"
    revision = "rev-1"
    objects: dict[str, bytes] = {}
    files: list[str] = []
    for name, rows in (
        ("primary_task/train-00000.parquet", train),
        ("primary_task/validation-00000.parquet", validation),
    ):
        if not rows:
            continue
        objects[f"datasets/{repository}@{revision}/{name}"] = _parquet_bytes(rows, _tydi_fields())
        files.append(name)
    _hub_install(monkeypatch, revision=revision, files=tuple(files), objects=objects)


def test_a_long_article_carries_its_questions_with_their_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tydi_hub(
        monkeypatch,
        validation=[_tydi_row(plaintext=_long_plaintext())],
    )

    chosen, revision, dropped = tydi_articles("en", count=1)

    assert revision == "rev-1"
    assert dropped == {}
    [(title, url, questions)] = chosen
    assert title == "Photosynthesis"
    assert url == TYDI_URL
    [question] = questions
    assert question.passage == PASSAGE
    assert question.minimal_answer == PASSAGE
    assert question.split == "validation"


def test_a_question_whose_annotators_disagreed_is_not_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A question with no agreed passage has no single page to be scored against, and is
    kept out even though its article still carries an answerable question."""
    _tydi_hub(
        monkeypatch,
        train=[
            _tydi_row(plaintext=_long_plaintext(), question="Where does it happen?"),
            _tydi_row(plaintext=_long_plaintext(), question="Disputed?", answerable=False),
        ],
    )

    chosen, _, _ = tydi_articles("en", count=1)

    [(_, _, questions)] = chosen
    assert [question.text for question in questions] == ["Where does it happen?"]


def test_a_short_article_is_not_a_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """The length floor keeps a question findable among a document's own pages rather than
    just picked out from the corpus."""
    _tydi_hub(
        monkeypatch,
        train=[
            _tydi_row(plaintext=_long_plaintext(), question="Long?"),
            _tydi_row(
                url="https://en.wikipedia.org/wiki/Tiny",
                plaintext="A very short article indeed.",
                question="Short?",
                answer="A very short article indeed.",
            ),
        ],
    )

    chosen, _, _ = tydi_articles("en", count=2)

    assert [title for title, _, _ in chosen] == ["Photosynthesis"]


def test_an_excluded_article_cannot_recur(monkeypatch: pytest.MonkeyPatch) -> None:
    """The confirmatory corpus's guarantee: it shares no document with `books-v1`."""
    other = "https://en.wikipedia.org/wiki/Cellular_respiration"
    _tydi_hub(
        monkeypatch,
        train=[
            _tydi_row(plaintext=_long_plaintext()),
            _tydi_row(url=other, plaintext=_long_plaintext(), question="And here?"),
        ],
    )

    chosen, _, _ = tydi_articles("en", count=1, exclude_urls=frozenset({TYDI_URL}))

    assert [url for _, url, _ in chosen] == [other]


def test_excluding_every_article_yields_an_empty_selection_rather_than_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirmatory build can exclude every article a shard offers, and used to fail on
    the very run the exclusion exists for: an inferred shortlist with nothing in it reaches
    `pyarrow.compute.is_in` as a null-typed value set, which it refuses with an
    `ArrowTypeError` rather than returning no rows."""
    _tydi_hub(monkeypatch, train=[_tydi_row(plaintext=_long_plaintext())])

    chosen, _, _ = tydi_articles("en", count=1, exclude_urls=frozenset({TYDI_URL}))

    assert chosen == []


def test_a_question_asked_twice_is_kept_once(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _tydi_row(plaintext=_long_plaintext())
    _tydi_hub(monkeypatch, train=[row, dict(row)])

    chosen, _, dropped = tydi_articles("en", count=1)

    [(_, _, questions)] = chosen
    assert len(questions) == 1
    assert dropped == {"duplicate_question": 1}


def test_selection_stops_once_it_has_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    """`count` is a ceiling rather than a filter: the loop stops instead of ranking the
    shard's every remaining article."""
    _tydi_hub(
        monkeypatch,
        train=[
            _tydi_row(plaintext=_long_plaintext(), question="First?"),
            _tydi_row(
                url="https://en.wikipedia.org/wiki/Second",
                plaintext=_long_plaintext(),
                question="Second?",
            ),
        ],
    )

    chosen, _, _ = tydi_articles("en", count=1)

    assert len(chosen) == 1


# -------------------------------------------------------------------- the Wikipedia side ---


def _revision_payload(
    revid: int, *, title: str = "Photosynthesis", timestamp: str = "2019-01-01T00:00:00Z"
) -> dict[str, Any]:
    return {
        "query": {
            "pages": [{"title": title, "revisions": [{"revid": revid, "timestamp": timestamp}]}]
        }
    }


def _parse_payload(html: str) -> dict[str, Any]:
    return {"parse": {"text": html}}


def _wiki_responder(
    pages: dict[str, Any], parses: dict[int, Any], requests: list[httpx.Request]
) -> Any:
    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        params = request.url.params
        if params["action"] == "query":
            payload = pages.get(params["rvstart"][:10], {"query": {"pages": [{}]}})
        else:
            payload = parses.get(int(params["oldid"]), {"error": {"code": "nosuchrevid"}})
        return httpx.Response(200, json=payload)

    return respond


def _wiki_client(
    pages: dict[str, Any], parses: dict[int, Any]
) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(_wiki_responder(pages, parses, requests))
    return httpx.AsyncClient(transport=transport), requests


async def test_the_revision_is_the_one_whose_text_holds_the_annotated_passage() -> None:
    pages = {"2019-01-01": _revision_payload(42)}
    parses = {42: _parse_payload(f"<p>{PASSAGE}.</p>")}
    client, requests = _wiki_client(pages, parses)

    best = await _revision(client, "en.wikipedia.org", "Photosynthesis", [PASSAGE])
    await client.aclose()

    assert best["revid"] == 42
    assert best["title"] == "Photosynthesis"
    assert best["match"] == 1.0
    # Every candidate date is tried, in order, before one is chosen.
    dates = [
        request.url.params["rvstart"][:10]
        for request in requests
        if request.url.params["action"] == "query"
    ]
    assert dates == list(SNAPSHOT_CANDIDATES)


async def test_a_date_with_no_revision_is_skipped_rather_than_fatal() -> None:
    pages = {"2019-07-01": _revision_payload(7)}
    parses = {7: _parse_payload(f"<p>{PASSAGE}.</p>")}
    client, _ = _wiki_client(pages, parses)

    best = await _revision(client, "en.wikipedia.org", "Photosynthesis", [PASSAGE])
    await client.aclose()

    assert best["revid"] == 7


async def test_a_revision_the_api_cannot_render_is_skipped_rather_than_fatal() -> None:
    """A deleted or unparseable `oldid`, or a throttle: one candidate of four, and the
    others still stand."""
    pages = {"2019-01-01": _revision_payload(1), "2019-04-01": _revision_payload(2)}
    parses = {2: _parse_payload(f"<p>{PASSAGE}.</p>")}
    client, _ = _wiki_client(pages, parses)

    best = await _revision(client, "en.wikipedia.org", "Photosynthesis", [PASSAGE])
    await client.aclose()

    assert best["revid"] == 2


async def test_the_better_matching_revision_wins() -> None:
    pages = {"2019-01-01": _revision_payload(1), "2019-04-01": _revision_payload(2)}
    parses = {
        1: _parse_payload("<p>Something else entirely about railway signalling.</p>"),
        2: _parse_payload(f"<p>{PASSAGE}.</p>"),
    }
    client, _ = _wiki_client(pages, parses)

    best = await _revision(client, "en.wikipedia.org", "Photosynthesis", [PASSAGE])
    await client.aclose()

    assert best["revid"] == 2
    assert best["match"] == 1.0


async def test_an_article_with_no_renderable_revision_is_refused() -> None:
    client, _ = _wiki_client({}, {})

    with pytest.raises(LookupError, match="no revision before"):
        await _revision(client, "en.wikipedia.org", "Photosynthesis", [PASSAGE])
    await client.aclose()


class _PrintingTab:
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.urls: list[str] = []
        self.styles: list[str] = []
        self.printed: list[str] = []
        self.closed = False

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        self.urls.append(url)

    async def add_style_tag(self, *, content: str) -> None:
        self.styles.append(content)

    async def pdf(self, *, path: str, format: str, print_background: bool) -> None:  # noqa: A002
        Path(path).write_bytes(self.content)
        self.printed.append(path)

    async def close(self) -> None:
        self.closed = True


class _PrintingBrowser:
    """A browser whose `pdf()` writes a real PDF of `content`."""

    version = "chromium-test"

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.tabs: list[_PrintingTab] = []
        self.headers: list[dict[str, str]] = []
        self.closed = False

    async def new_page(self, *, extra_http_headers: dict[str, str]) -> _PrintingTab:
        self.headers.append(extra_http_headers)
        tab = _PrintingTab(self.content)
        self.tabs.append(tab)
        return tab

    async def close(self) -> None:
        self.closed = True


async def test_a_revision_is_printed_to_a4_with_the_viewers_chrome_hidden(
    tmp_path: Path,
) -> None:
    target = tmp_path / "wiki.pdf"
    browser = _PrintingBrowser(born_digital_pdf([LINE]))

    await _print(browser, "en.wikipedia.org", 42, target)

    assert target.exists()
    [tab] = browser.tabs
    assert tab.urls == ["https://en.wikipedia.org/w/index.php?oldid=42"]
    assert "#mw-revision-info" in tab.styles[0]
    assert tab.printed == [str(target)]
    assert tab.closed
    assert browser.headers[0]["User-Agent"] == pixel_corpus.AGENT


def _question(
    text: str = "what does photosynthesis convert?",
    passage: str = PASSAGE,
    minimal_answer: str = ANSWER,
) -> Question:
    return Question(text=text, passage=passage, minimal_answer=minimal_answer, split="train")


def _article_record(*questions: Question) -> dict[str, Any]:
    return {
        "title": "Photosynthesis",
        "url": TYDI_URL,
        "questions": [asdict(question) for question in questions],
    }


async def test_an_article_labels_the_pages_its_questions_are_answered_on(
    tmp_path: Path,
) -> None:
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    client, _ = _wiki_client(
        {"2019-01-01": _revision_payload(42)}, {42: _parse_payload(f"<p>{PASSAGE}.</p>")}
    )
    browser = _PrintingBrowser(born_digital_pdf([PASSAGE]))

    part = await _article(
        client, browser, "en", pdfs, _article_record(_question()), host="en.wikipedia.org"
    )
    await client.aclose()

    assert part["dropped"] == {}
    [document] = part["documents"]
    assert document["id"] == "wiki-en-42"
    assert document["pages"] == 1
    [query] = part["queries"]
    assert query["language"] == "en"
    assert query["relevant"] == ({"document": "wiki-en-42", "page": 1, "grade": 1},)
    assert query["source"]["located"]["head"] == 1.0
    # The PDF is named for the revision, so a re-run reuses it rather than reprinting.
    assert (pdfs / "wiki-en-42.pdf").exists()


async def test_a_passage_that_cannot_be_located_is_dropped(tmp_path: Path) -> None:
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    client, _ = _wiki_client(
        {"2019-01-01": _revision_payload(42)}, {42: _parse_payload(f"<p>{PASSAGE}.</p>")}
    )
    browser = _PrintingBrowser(born_digital_pdf(["An entirely unrelated printed page."]))
    question = _question(passage="unfindable passage about torque limits")

    part = await _article(
        client, browser, "en", pdfs, _article_record(question), host="en.wikipedia.org"
    )
    await client.aclose()

    assert part["queries"] == []
    assert part["dropped"] == {"passage_not_located": 1}


async def test_a_minimal_answer_missing_from_the_located_page_is_dropped(
    tmp_path: Path,
) -> None:
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    client, _ = _wiki_client(
        {"2019-01-01": _revision_payload(42)}, {42: _parse_payload(f"<p>{PASSAGE}.</p>")}
    )
    browser = _PrintingBrowser(born_digital_pdf([PASSAGE]))
    question = _question(minimal_answer="quantum tunnelling")

    part = await _article(
        client, browser, "en", pdfs, _article_record(question), host="en.wikipedia.org"
    )
    await client.aclose()

    assert part["queries"] == []
    assert part["dropped"] == {"minimal_answer_not_on_located_pages": 1}


async def test_an_already_printed_revision_is_not_printed_again(tmp_path: Path) -> None:
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    (pdfs / "wiki-en-42.pdf").write_bytes(born_digital_pdf([PASSAGE]))
    client, _ = _wiki_client(
        {"2019-01-01": _revision_payload(42)}, {42: _parse_payload(f"<p>{PASSAGE}.</p>")}
    )
    browser = _PrintingBrowser(b"unused")

    part = await _article(
        client, browser, "en", pdfs, _article_record(_question()), host="en.wikipedia.org"
    )
    await client.aclose()

    assert browser.tabs == []
    assert len(part["queries"]) == 1


def test_the_selection_is_the_expensive_half_kept_on_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    def articles(*args: Any, **kwargs: Any) -> Any:
        return (
            [("Photosynthesis", TYDI_URL, [_question()])],
            "rev-9",
            collections.Counter({"duplicate_question": 2}),
        )

    monkeypatch.setattr(pixel_corpus, "tydi_articles", articles)

    selection = _selection("en", count=1)

    assert selection["revision"] == "rev-9"
    assert selection["dropped"] == {"duplicate_question": 2}
    [article] = selection["articles"]
    assert article["title"] == "Photosynthesis"
    assert article["url"] == TYDI_URL
    assert article["questions"][0]["split"] == "train"


# ----------------------------------------------------------------- the whole-language run ---


def _install_printer(monkeypatch: pytest.MonkeyPatch, browser: Any) -> None:
    from playwright import async_api

    class _Chromium:
        def __init__(self) -> None:
            self.launched: list[tuple[str | None, bool | None]] = []

        async def launch(self, *, channel: str | None, headless: bool | None) -> Any:
            self.launched.append((channel, headless))
            return browser

    class _Driver:
        def __init__(self) -> None:
            self.chromium = _Chromium()

        async def __aenter__(self) -> _Driver:
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    monkeypatch.setattr(async_api, "async_playwright", _Driver)


def _install_wikipedia(
    monkeypatch: pytest.MonkeyPatch, pages: dict[str, Any], parses: dict[int, Any]
) -> None:
    requests: list[httpx.Request] = []
    responder = _wiki_responder(pages, parses, requests)
    original = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return original(transport=httpx.MockTransport(responder), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


def _write_selection(destination: Path, language: str, *articles: dict[str, Any]) -> None:
    (destination / f"part-tydi-{language}-selection.json").write_text(
        json.dumps({"revision": "rev-1", "dropped": {}, "articles": list(articles)}),
        encoding="utf-8",
    )


async def test_a_language_is_banked_article_by_article(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    destination = pdfs.parent
    _write_selection(destination, "en", _article_record(_question()))
    _install_printer(monkeypatch, _PrintingBrowser(born_digital_pdf([PASSAGE])))
    _install_wikipedia(
        monkeypatch,
        {"2019-01-01": _revision_payload(42)},
        {42: _parse_payload(f"<p>{PASSAGE}.</p>")},
    )

    result = await build_wikipedia("en", pdfs, count=1, channel="chrome")

    assert [document["id"] for document in result["documents"]] == ["wiki-en-42"]
    assert len(result["queries"]) == 1
    assert result["provenance"]["revision"] == "rev-1"
    assert (destination / "part-tydi-en-00.json").exists()


async def test_an_article_that_cannot_be_rendered_is_recorded_rather_than_fatal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Recorded attrition for one article, not a reason to throw away the twenty-four that
    worked."""
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    _write_selection(pdfs.parent, "en", _article_record(_question()))
    browser = _PrintingBrowser(born_digital_pdf([PASSAGE]))
    _install_printer(monkeypatch, browser)
    _install_wikipedia(monkeypatch, {}, {})

    result = await build_wikipedia("en", pdfs, count=1, channel="chrome")

    assert result["documents"] == []
    assert result["provenance"]["dropped"] == {"revision_unavailable": 1}
    assert not (pdfs.parent / "part-tydi-en-00.json").exists()
    assert browser.tabs == []


async def test_a_finished_article_is_reused_rather_than_reprinted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    destination = pdfs.parent
    _write_selection(destination, "en", _article_record(_question()))
    finished = {
        "documents": [{"id": "wiki-en-42"}],
        "queries": [{"id": "q1"}],
        "dropped": {},
    }
    (destination / "part-tydi-en-00.json").write_text(json.dumps(finished), encoding="utf-8")
    browser = _PrintingBrowser(b"unused")
    _install_printer(monkeypatch, browser)
    _install_wikipedia(monkeypatch, {}, {})

    result = await build_wikipedia("en", pdfs, count=1, channel="chrome")

    assert result["documents"] == [{"id": "wiki-en-42"}]
    assert result["queries"] == [{"id": "q1"}]
    assert browser.tabs == []


def test_a_language_half_is_run_in_one_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`_run_wikipedia` is the stage `build` registers per language: one event loop, closed
    before the next language's."""
    pdfs = tmp_path / PDF_DIRECTORY
    pdfs.mkdir()
    _write_selection(pdfs.parent, "en", _article_record(_question()))
    _install_printer(monkeypatch, _PrintingBrowser(born_digital_pdf([PASSAGE])))
    _install_wikipedia(
        monkeypatch,
        {"2019-01-01": _revision_payload(42)},
        {42: _parse_payload(f"<p>{PASSAGE}.</p>")},
    )

    result = _run_wikipedia("en", pdfs, count=1, channel="chrome")

    assert [document["id"] for document in result["documents"]] == ["wiki-en-42"]


# -------------------------------------------------------------------- caching a stage ---


def test_a_cached_unit_is_computed_once_and_then_read(tmp_path: Path) -> None:
    calls: list[int] = []

    def produce() -> dict[str, Any]:
        calls.append(1)
        return {"value": 1}

    path = tmp_path / "part.json"

    assert _cached(path, produce) == {"value": 1}
    assert _cached(path, produce) == {"value": 1}

    assert calls == [1]
    assert json.loads(path.read_text(encoding="utf-8")) == {"value": 1}


def test_a_stage_reports_what_it_produced(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    part = _stage(
        tmp_path,
        "vidore-industrial",
        lambda: {"documents": [{"id": "a"}, {"id": "b"}], "queries": [{"id": "q"}]},
    )

    assert [document["id"] for document in part["documents"]] == ["a", "b"]
    assert "vidore-industrial: 2 documents, 1 queries" in capsys.readouterr().out


def test_a_vidore_part_is_a_manifest_shaped_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    document = Document(
        id="D",
        language="en",
        title="D",
        kind="book",
        pages=1,
        pdf="pdfs/D.pdf",
        sha256="a" * 64,
        licence="CC BY 4.0",
    )
    query = Query(id="q", language="en", text="t", evidence=("text",), relevant=(Relevant("D", 1),))
    monkeypatch.setattr(
        pixel_corpus,
        "build_vidore",
        lambda subset, doc_ids, pdfs: ([document], [query], {"dataset": "v"}),
    )

    part = _vidore_part("industrial", ["D"], tmp_path)

    assert part["documents"][0]["id"] == "D"
    assert part["queries"][0]["relevant"] == ({"document": "D", "page": 1, "grade": 1},)
    assert part["provenance"] == {"dataset": "v"}


# ------------------------------------------------------------------------ the whole build ---


def _part(name: str) -> dict[str, Any]:
    return {
        "documents": [{"id": f"{name}-d", "sha256": "a" * 64, "pages": 1, "language": "en"}],
        "queries": [{"id": f"{name}-q", "language": "en", "text": "t", "relevant": []}],
        "provenance": {"dataset": name},
    }


def test_the_manifest_fingerprints_exactly_what_it_published(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    produced = {"vidore-industrial": _part("vidore-industrial"), "tydi-en": _part("tydi-en")}

    def stage(destination: Path, name: str, produce: Any) -> dict[str, Any]:
        return produced[name]

    monkeypatch.setattr(pixel_corpus, "_stage", stage)
    destination = tmp_path / "books-v1"

    manifest = build(
        destination,
        languages=("en",),
        channel="chrome",
        vidore_documents=(VidoreDocument("industrial", "D"),),
    )

    assert manifest["name"] == "books-v1"
    assert manifest["fingerprint"] == fingerprint(manifest["documents"], manifest["queries"])
    assert set(manifest["provenance"]) == {"vidore-industrial", "tydi-en"}
    assert (destination / PDF_DIRECTORY).is_dir()
    written = json.loads((destination / MANIFEST_FILE).read_text(encoding="utf-8"))
    assert written["fingerprint"] == manifest["fingerprint"]
    assert [document["id"] for document in written["documents"]] == [
        "vidore-industrial-d",
        "tydi-en-d",
    ]


# --------------------------------------------------------------------- the entry point ---


def _stub_build(monkeypatch: pytest.MonkeyPatch, captured: dict[str, Any]) -> None:
    documents = [{"id": "D", "sha256": "a" * 64, "pages": 1}]
    queries = [{"id": "q", "language": "en", "text": "t", "relevant": []}]

    def build_(destination: Path, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        manifest = {"fingerprint": "f" * 16, "documents": documents, "queries": queries}
        destination.mkdir(parents=True, exist_ok=True)
        (destination / MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
        return manifest

    monkeypatch.setattr(pixel_corpus, "build", build_)


def test_the_entry_point_reports_the_fingerprint_it_wrote(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, Any] = {}
    _stub_build(monkeypatch, captured)
    out = tmp_path / "books-v1"

    code = main(["--out", str(out), "--wikipedia", "en", "--vidore-documents", "v1"])

    assert code == EXIT_OK
    assert captured["languages"] == ["en"]
    assert captured["vidore_documents"] is pixel_corpus.VIDORE_DOCUMENTS
    assert "f" * 16 in capsys.readouterr().out
    assert (out / MANIFEST_FILE).exists()


def test_the_confirmatory_document_list_is_selectable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}
    _stub_build(monkeypatch, captured)

    code = main(["--out", str(tmp_path / "confirmatory"), "--vidore-documents", "confirmatory"])

    assert code == EXIT_OK
    assert captured["vidore_documents"] is pixel_corpus.VIDORE_DOCUMENTS_CONFIRMATORY
    assert captured["exclude_urls"] == frozenset()


def test_an_exclude_manifest_supplies_the_urls_that_must_not_recur(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    existing = tmp_path / "books-v1.json"
    existing.write_text(
        json.dumps(
            {
                "documents": [
                    {"id": "a", "source": {"tydi_url": TYDI_URL}},
                    {"id": "b", "source": {"dataset": "vidore/vidore_v3_industrial"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    captured: dict[str, Any] = {}
    _stub_build(monkeypatch, captured)

    code = main(["--out", str(tmp_path / "confirmatory"), "--exclude-manifest", str(existing)])

    assert code == EXIT_OK
    assert captured["exclude_urls"] == frozenset({TYDI_URL})


def test_a_corpus_that_could_not_be_built_is_unrunnable_rather_than_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit two, not zero: a builder that failed and a builder that found nothing are
    different problems."""

    def explode(destination: Path, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("the Hub is unreachable")

    monkeypatch.setattr(pixel_corpus, "build", explode)

    code = main(["--out", str(tmp_path / "nowhere")])

    assert code == EXIT_UNRUNNABLE
    assert "could not be built" in capsys.readouterr().err
