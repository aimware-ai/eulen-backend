"""The adopted OCR engine, behind the protocol every rejected candidate also implemented.

**How well it reads is not this file's question** — that is `eval/ocr/acceptance-v1`'s, and it
took 86 cases and a real service to answer. What these tests hold is everything the score
would be worthless without: that a polygon in the service's coordinate space becomes the
rectangle `EULEN_UX_BLUEPRINT.md` §6.2's highlight is drawn from, that a paragraph role
becomes the block kind §10.3.1's discard reads, that a rotated key takes effect on the next
page rather than the next deploy, and that a failure at the provider never arrives carrying
the provider's own words.

The geometry assertions are the load-bearing ones. §10.4 names reconciling coordinate spaces
"cheap up front and expensive later"; a wrong rectangle produces a corpus that has to be
re-ingested to fix, and nothing fails while it is being written.
"""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

import azure.ai.documentintelligence as sdk
import pytest
import requests
import urllib3
from azure.ai.documentintelligence.models import AnalyzeResult
from azure.core.exceptions import HttpResponseError, ServiceRequestError
from azure.core.pipeline.transport import RequestsTransport
from PIL import Image
from requests.adapters import HTTPAdapter

from eulen.inference.client import CredentialReference
from eulen.knowledge.ingestion import azure_ocr
from eulen.knowledge.ingestion.azure_ocr import (
    ANALYSIS_MODEL,
    API_VERSION,
    AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
    SERVICE_DOWN,
    AzureDocumentIntelligenceEngine,
    OcrServiceError,
)
from eulen.knowledge.ingestion.checkpoint import PageOutcome
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    OcrEngine,
    PageImage,
)
from tests.eulen.knowledge.ingestion.conftest import png

ENDPOINT = "https://eulen-ocr.test.cognitiveservices.azure.com/"

WIDTH, HEIGHT = 320, 90

BODY = "Cell Structure The mitochondrion. 214"
"""One content string, so every span offset below indexes something real."""


def _page(number: int = 1) -> PageImage:
    return PageImage(
        number=number, content=png(width=WIDTH, height=HEIGHT), width=WIDTH, height=HEIGHT
    )


def _credential(keys: list[str] | None = None) -> CredentialReference:
    held = keys if keys is not None else ["k" * 32]
    return CredentialReference(entry_point="INGESTION_OCR_API_KEY", read=lambda: held[-1])


def _box(x0: float, y0: float, x1: float, y1: float) -> list[float]:
    """Four corners as the service reports them: eight flat numbers, top-left origin."""
    return [x0, y0, x1, y0, x1, y1, x0, y1]


def _analysis(
    *,
    paragraphs: list[dict[str, Any]] | None = None,
    words: list[dict[str, Any]] | None = None,
    lines: list[dict[str, Any]] | None = None,
    tables: list[dict[str, Any]] | None = None,
    width: float = float(WIDTH),
    height: float | None = None,
    unit: str = "pixel",
    warnings: list[dict[str, Any]] | None = None,
) -> AnalyzeResult:
    return AnalyzeResult(
        {
            "apiVersion": API_VERSION,
            "modelId": ANALYSIS_MODEL,
            "stringIndexType": "textElements",
            "content": BODY,
            "pages": [
                {
                    "pageNumber": 1,
                    "width": width,
                    "height": height if height is not None else width * HEIGHT / WIDTH,
                    "unit": unit,
                    "words": words or [],
                    "lines": lines or [],
                    "spans": [{"offset": 0, "length": len(BODY)}],
                }
            ],
            "paragraphs": paragraphs or [],
            "tables": tables or [],
            "warnings": warnings or [],
        }
    )


class _Poller:
    def __init__(self, result: AnalyzeResult, *, finished: bool = True) -> None:
        self._result = result
        self._finished = finished
        self.timeout: float | None = None

    def result(self, timeout: float | None = None) -> AnalyzeResult:
        self.timeout = timeout
        return self._result

    def done(self) -> bool:
        return self._finished


class _Service:
    """A stand-in `DocumentIntelligenceClient` that records what it was asked."""

    def __init__(self, results: list[AnalyzeResult | Exception]) -> None:
        self.results = list(results)
        self.constructed: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.finishes = True

    def factory(self, **kwargs: Any) -> _Service:
        self.constructed.append(kwargs)
        self.credential = kwargs["credential"]
        return self

    def begin_analyze_document(self, model_id: str, body: Any, **kwargs: Any) -> _Poller:
        self.calls.append(
            {
                "model_id": model_id,
                "bytes": body.bytes_source,
                "key": self.credential.key,
                "kwargs": kwargs,
            }
        )
        answer = self.results.pop(0) if self.results else _analysis()
        if isinstance(answer, Exception):
            raise answer
        self.poller = _Poller(answer, finished=self.finishes)
        return self.poller


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> _Service:
    stub = _Service([])
    monkeypatch.setattr(sdk, "DocumentIntelligenceClient", stub.factory)
    return stub


class _Clock:
    """The time the engine reads, advanced only by the engine's own waits — so a deadline test
    is exact and never actually sleeps."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(azure_ocr, "monotonic", fake.monotonic)
    monkeypatch.setattr(azure_ocr, "sleep", fake.sleep)
    return fake


class _Response:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


def _refused(status: int, headers: dict[str, str] | None = None) -> HttpResponseError:
    """A refusal as the service sends one, prose and all — the prose must never travel."""
    failure = HttpResponseError(
        message="Requests to the Analyze operation have exceeded the rate limit of your tier"
    )
    failure.status_code = status
    # `_stated_wait` reads three headers off `.response` and nothing else, so a two-field
    # stand-in is the whole of what this test needs. The cast says so out loud rather than
    # importing azure-core's private `_HttpResponseCommonAPI` to make the stub satisfy it.
    failure.response = cast(Any, _Response(headers or {}))
    return failure


def _answered(status: int, code: str, inner: str | None = None) -> HttpResponseError:
    """A failure carrying the body the service documents, as the SDK raises it."""
    error: dict[str, Any] = {"code": code, "message": "prose"}
    if inner is not None:
        error["innererror"] = {"code": inner, "message": "prose"}
    body = json.dumps({"status": "failed", "error": error})
    response = SimpleNamespace(status_code=status, reason="", headers={}, text=lambda: body)
    return HttpResponseError(response=cast(Any, response))


def _engine(**kwargs: Any) -> AzureDocumentIntelligenceEngine:
    kwargs.setdefault("endpoint", ENDPOINT)
    kwargs.setdefault("credential", _credential())
    return AzureDocumentIntelligenceEngine(**kwargs)


# ------------------------------------------------------------------- the protocol ---


def test_the_adopted_engine_satisfies_the_engine_protocol() -> None:
    """The property that let a bake-off change a configuration value rather than a pipeline —
    and the one that has to survive the winner being a hosted service rather than a library."""
    assert isinstance(_engine(), OcrEngine)


def test_the_engine_names_itself_stably() -> None:
    """`corpus_documents.parse_engine` stores this. A name that moved would orphan every row
    written under the old one, and §10.3.4's per-engine attribution reads it back."""
    assert _engine().name == AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert AZURE_DOCUMENT_INTELLIGENCE_ENGINE == "azure-document-intelligence"


def test_handwriting_is_still_configuration_rather_than_a_default() -> None:
    """This engine cleared §10.3.4's handwriting bar, and it still does not declare the
    capability itself.

    The flag answers from what a run recorded (`runtime.py` reads it into the engine), so the
    day a corpus of real Jordanian handwriting says otherwise the product stops claiming the
    capability without a code change — which is §7.6's rule that a capability nobody measured
    is never claimed, applied to the engine that did measure it.
    """
    assert not _engine().handles_handwriting()
    assert _engine(handwriting_accepted=True).handles_handwriting()


# -------------------------------------------------------------- honest availability ---


@pytest.mark.parametrize(
    ("endpoint", "key"),
    [(None, "k" * 32), (ENDPOINT, None), (ENDPOINT, "   "), ("", "k" * 32)],
)
def test_a_half_configuration_is_unavailable_rather_than_broken(
    endpoint: str | None, key: str | None
) -> None:
    """§32.44. An endpoint without a key would fail on the first upload a student waited for;
    an unavailable engine removes the image route from what is ever offered."""
    assert not _engine(
        endpoint=endpoint, credential=_credential([key] if key else [""])
    ).available()


def test_a_configured_engine_is_available() -> None:
    assert _engine().available()


def test_recognising_without_an_endpoint_names_the_variable_and_not_the_key() -> None:
    """The failure has to be actionable and must not become a second place a credential can
    appear (§21.1)."""
    with pytest.raises(DocumentParseError, match="INGESTION_OCR_ENDPOINT"):
        _engine(endpoint=None).recognise((_page(),))


# ------------------------------------------------------------------ what is asked for ---


def test_the_measured_model_and_the_pinned_api_version_are_what_is_sent(
    service: _Service,
) -> None:
    """`prebuilt-layout` and `2024-11-30` are the pair every published number describes.

    `prebuilt-read` is a seventh of the price and returns no paragraphs, no roles and no
    tables — a swap would withdraw §10.4's addressing while the report still claimed to
    describe the running system.
    """
    page = _page()

    _engine().recognise((page,))

    assert service.constructed[0]["endpoint"] == ENDPOINT
    assert service.constructed[0]["api_version"] == API_VERSION
    assert service.calls[0]["model_id"] == ANALYSIS_MODEL == "prebuilt-layout"
    assert service.calls[0]["bytes"] == page.content


def test_nothing_but_the_page_pixels_is_sent_to_the_service(service: _Service) -> None:
    """Data minimisation, held at the request rather than promised in prose.

    Hosted OCR is approved on the condition that only what the operation needs may leave the
    system, and what it needs is the image and the pinned model. A later change that attached a
    filename, a `locale`, a page range or a document URL would move content or metadata out of
    the process, and this is the assertion that would fail.
    """
    page = _page()

    _engine().recognise((page,))

    call = service.calls[0]
    assert call["bytes"] == page.content
    assert call["kwargs"] == {}
    assert call["model_id"] == ANALYSIS_MODEL


def test_a_page_within_the_side_limit_is_sent_byte_for_byte(service: _Service) -> None:
    """10,000 pixels is the service's per-side maximum, so a page exactly at it is not touched."""
    page = PageImage(number=1, content=png(width=10_000, height=60), width=10_000, height=60)

    _engine().recognise((page,))

    assert service.calls[0]["bytes"] == page.content


@pytest.mark.parametrize(
    ("width", "height", "sent"),
    [
        (1_080, 20_000, (540, 10_000)),
        (12_000, 3_000, (10_000, 2_500)),
        (10_001, 100, (10_000, 100)),
    ],
    ids=["a-long-screenshot", "a-panorama", "one-pixel-over"],
)
def test_a_page_with_a_side_over_the_limit_is_reduced_to_fit_with_its_proportions_kept(
    service: _Service, width: int, height: int, sent: tuple[int, int]
) -> None:
    """Microsoft documents 50 to 10,000 pixels *per side*; Eulen's own cap is a pixel count, so
    these pass it (21.6, 36 and 1.0 megapixels) and would have been refused by the service
    after the upload was accepted."""
    page = PageImage(number=1, content=png(width=width, height=height), width=width, height=height)

    _engine().recognise((page,))

    with Image.open(io.BytesIO(service.calls[0]["bytes"])) as received:
        assert received.size == sent


def test_a_reduced_page_still_lands_every_rectangle_where_the_full_size_page_would(
    service: _Service,
) -> None:
    """**The reason the reduction is applied to the bytes sent and nowhere else.** The service
    answers in the reduced image's pixels (540 x 10,000); the stored page is 1,080 x 20,000; the
    rectangle a citation highlights is a fraction of the page, so both must give the same one."""
    page = PageImage(number=1, content=png(width=1_080, height=20_000), width=1_080, height=20_000)
    service.results = [
        _analysis(
            width=540.0,
            height=10_000.0,
            paragraphs=[
                {
                    "content": "Cell Structure",
                    "boundingRegions": [{"pageNumber": 1, "polygon": _box(54, 1_000, 270, 3_000)}],
                    "spans": [{"offset": 0, "length": 14}],
                }
            ],
        )
    ]

    block = _engine().recognise((page,)).pages[0].blocks[0]

    assert block.bbox is not None
    assert block.bbox.left == pytest.approx(0.1)
    assert block.bbox.width == pytest.approx(0.4)
    assert block.bbox.top == pytest.approx(0.1)
    assert block.bbox.height == pytest.approx(0.2)


def test_a_page_too_thin_to_reduce_fails_before_the_upload_with_no_provider_words(
    service: _Service,
) -> None:
    """40 x 12,000 would be 33 pixels wide at the limit, and a 40-pixel strip is under the 50 the
    service reads at any length: neither is uploaded."""
    for width, height in ((40, 12_000), (400, 40)):
        page = PageImage(
            number=1, content=png(width=width, height=height), width=width, height=height
        )

        with pytest.raises(DocumentParseError, match="under 50 pixels"):
            _engine().recognise((page,))

    assert service.calls == []


def test_one_analysis_per_rendered_page(service: _Service) -> None:
    """Pages are billed one at a time and §10.3.2's branch renders only the ones that need
    OCR, so the call count is the cost §18.9 Group C actually pays."""
    service.results = [_analysis(), _analysis(), _analysis()]

    document = _engine().recognise((_page(1), _page(2), _page(3)))

    assert len(service.calls) == 3
    assert document.page_count == 3
    assert [page.number for page in document.pages] == [1, 2, 3]


def test_the_credential_is_resolved_for_every_page_rather_than_captured(
    service: _Service,
) -> None:
    """§9.3, §21.1. The client is built once — it owns a connection pool — but a rotated key
    takes effect on the next page rather than the next deploy."""
    keys = ["a" * 32]
    engine = _engine(credential=_credential(keys))
    service.results = [_analysis(), _analysis()]

    engine.recognise((_page(),))
    keys.append("b" * 32)
    engine.recognise((_page(),))

    assert len(service.constructed) == 1
    assert [call["key"] for call in service.calls] == ["a" * 32, "b" * 32]


# ---------------------------------------------------------------------- the geometry ---


def test_a_polygon_becomes_the_rectangle_a_citation_is_highlighted_from(
    service: _Service,
) -> None:
    """§10.4's whole reason for existing, on one exactly-computable box.

    32/320 and 9/90 of a 320x90 page, expressed as fractions of the visible page with a
    top-left origin — the space `corpus_chunks.bbox` stores and `geometry.normalise` is the
    only producer of.
    """
    service.results = [
        _analysis(
            paragraphs=[
                {
                    "content": "Cell Structure",
                    "boundingRegions": [{"pageNumber": 1, "polygon": _box(32, 9, 288, 27)}],
                    "spans": [{"offset": 0, "length": 14}],
                }
            ]
        )
    ]

    block = _engine().recognise((_page(),)).pages[0].blocks[0]

    assert block.page == 1
    assert block.bbox is not None
    assert block.bbox.left == pytest.approx(0.1)
    assert block.bbox.width == pytest.approx(0.8)
    assert block.bbox.top == pytest.approx(0.1)
    assert block.bbox.height == pytest.approx(0.2)


def test_a_page_reported_in_another_unit_lands_in_the_same_rectangle(
    service: _Service,
) -> None:
    """The service reports pixels for a rasterised page and inches for a PDF.

    The scale is derived from the two widths rather than from the unit's name, so a third
    unit would still be correct — and a rectangle means the same thing whichever the service
    chose.
    """
    service.results = [
        _analysis(
            unit="inch",
            width=4.0,
            paragraphs=[
                {
                    "content": "Cell Structure",
                    "boundingRegions": [
                        {"pageNumber": 1, "polygon": _box(0.4, 0.1125, 3.6, 0.3375)}
                    ],
                    "spans": [{"offset": 0, "length": 14}],
                }
            ],
        )
    ]

    block = _engine().recognise((_page(),)).pages[0].blocks[0]

    assert block.bbox is not None
    assert block.bbox.left == pytest.approx(0.1)
    assert block.bbox.width == pytest.approx(0.8)
    assert block.bbox.top == pytest.approx(0.1)


def test_a_paragraph_without_geometry_carries_neither_page_nor_rectangle(
    service: _Service,
) -> None:
    """§10.4's pairing rule, held at the adapter rather than discovered at the check
    constraint: a bbox without a page addresses nothing, and a page whose rectangle was lost
    cannot satisfy §10.12's second verification."""
    service.results = [
        _analysis(
            paragraphs=[
                {"content": "Cell Structure", "spans": [{"offset": 0, "length": 14}]},
                {
                    "content": "The mitochondrion.",
                    "boundingRegions": [{"pageNumber": 1, "polygon": [0.0, 0.0, 10.0]}],
                    "spans": [{"offset": 15, "length": 18}],
                },
            ]
        )
    ]

    blocks = _engine().recognise((_page(),)).pages[0].blocks

    assert [(block.page, block.bbox) for block in blocks] == [(None, None), (None, None)]


# -------------------------------------------------------------------------- the kinds ---


def test_only_the_roles_that_cannot_delete_content_are_believed() -> None:
    """The service's furniture roles are read as ordinary text, and that is a measurement.

    `chunking.py` drops `FURNITURE` outright, so a wrong furniture label is a paragraph
    deleted from the corpus with nothing failing while it happens. Reading the service's
    `pageHeader`/`pageFooter`/`pageNumber` that way was scored over all 86 cases of
    `eval/ocr/acceptance-v1` and made every page it touched worse — 0.7551 to 0.7499 mean
    fidelity, and on `en-typeset-000` a 127-character body sentence labelled `pageHeader`.

    `HEADING` survives chunking, so a wrong heading costs a label rather than a paragraph.
    That asymmetry is the whole rule, and it is asserted here because a later "improvement"
    that adds the furniture roles back would silently start deleting content.
    """
    from eulen.knowledge.ingestion.azure_ocr import _kind

    assert _kind("title", False) is BlockKind.HEADING
    assert _kind("sectionHeading", False) is BlockKind.HEADING
    assert _kind("pageHeader", False) is BlockKind.TEXT
    assert _kind("pageFooter", False) is BlockKind.TEXT
    assert _kind("pageNumber", False) is BlockKind.TEXT
    assert _kind("footnote", False) is BlockKind.TEXT
    assert _kind(None, False) is BlockKind.TEXT
    assert _kind("title", True) is BlockKind.TABLE


def test_no_block_this_engine_produces_is_ever_discarded_as_furniture(
    service: _Service,
) -> None:
    """The same rule at the boundary rather than in the helper, so it holds end to end."""
    service.results = [
        _analysis(
            paragraphs=[
                {
                    "role": "pageHeader",
                    "content": "Cell Structure",
                    "spans": [{"offset": 0, "length": 14}],
                },
                {"role": "pageNumber", "content": "214", "spans": [{"offset": 34, "length": 3}]},
            ]
        )
    ]

    blocks = _engine().recognise((_page(),)).pages[0].blocks

    assert BlockKind.FURNITURE not in {block.kind for block in blocks}


def test_a_paragraph_inside_a_table_is_a_table_block(service: _Service) -> None:
    """Matched on the analysis's own character spans rather than on overlapping rectangles.

    The service reports table cells and paragraphs over one content string, so a span test is
    exact where a geometric one would be a threshold nobody measured.
    """
    service.results = [
        _analysis(
            paragraphs=[
                {"content": "Cell Structure", "spans": [{"offset": 0, "length": 14}]},
                {"content": "214", "spans": [{"offset": 34, "length": 3}]},
            ],
            tables=[
                {
                    "rowCount": 1,
                    "columnCount": 1,
                    "cells": [],
                    "spans": [{"offset": 34, "length": 3}],
                }
            ],
        )
    ]

    blocks = _engine().recognise((_page(),)).pages[0].blocks

    assert [block.kind for block in blocks] == [BlockKind.TEXT, BlockKind.TABLE]


# -------------------------------------------------------------------- the confidences ---


def test_confidence_is_the_mean_of_what_the_service_actually_scored(
    service: _Service,
) -> None:
    """Per word, because that is the only score the layout model reports.

    The page's is the mean of its words' — reporting the minimum would let one smudged word
    condemn a clean page — and a block's is the mean of the words its own span covers, so
    §10.3.3's gate 1 reads a measurement rather than a default.
    """
    service.results = [
        _analysis(
            paragraphs=[
                {"content": "Cell Structure", "spans": [{"offset": 0, "length": 14}]},
                {"content": "The mitochondrion.", "spans": [{"offset": 15, "length": 18}]},
            ],
            words=[
                {
                    "content": "Cell",
                    "polygon": _box(0, 0, 8, 8),
                    "span": {"offset": 0, "length": 4},
                    "confidence": 0.9,
                },
                {
                    "content": "Structure",
                    "polygon": _box(9, 0, 20, 8),
                    "span": {"offset": 5, "length": 9},
                    "confidence": 0.8,
                },
                {
                    "content": "The",
                    "polygon": _box(0, 9, 8, 17),
                    "span": {"offset": 15, "length": 3},
                    "confidence": 0.4,
                },
            ],
        )
    ]

    page = _engine().recognise((_page(),)).pages[0]

    assert page.confidence == pytest.approx((0.9 + 0.8 + 0.4) / 3)
    assert page.blocks[0].confidence == pytest.approx(0.85)
    assert page.blocks[1].confidence == pytest.approx(0.4)


def test_an_unscored_page_reports_no_confidence_rather_than_one(service: _Service) -> None:
    """`parsers.py`'s rule: §10.3.3 publishes its own precision and recall, and a fabricated
    confidence would make that number a fiction about a real cost model."""
    service.results = [
        _analysis(
            paragraphs=[{"content": "Cell Structure", "spans": [{"offset": 0, "length": 14}]}]
        )
    ]

    page = _engine().recognise((_page(),)).pages[0]

    assert page.confidence is None
    assert page.blocks[0].confidence is None


# ------------------------------------------------------------------------ the shape ---


def test_the_document_records_what_produced_it(service: _Service) -> None:
    """`born_digital=False` is the branch §10.3.2's cost model turns on, and it is only
    assertable by instrumentation if the instrument exists."""
    service.results = [
        _analysis(
            paragraphs=[{"content": "Cell Structure", "spans": [{"offset": 0, "length": 14}]}]
        )
    ]

    document = _engine().recognise((_page(),))

    assert document.engine == AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert not document.born_digital
    assert document.text == "Cell Structure"


def test_a_page_with_no_text_is_an_empty_page_rather_than_a_missing_one(
    service: _Service,
) -> None:
    """A page with nothing on it stays in the document, empty. Dropping it would make it
    indistinguishable from a page nobody scanned."""
    service.results = [_analysis()]

    document = _engine().recognise((_page(),))

    assert [page.number for page in document.pages] == [1]
    assert document.pages[0].blocks == ()


def test_lines_are_the_fallback_when_the_layout_model_grouped_nothing(
    service: _Service,
) -> None:
    """A page the layout model returned no paragraph for is a page with text on it either
    way, and losing it would be a silent hole in a scanned book."""
    service.results = [
        _analysis(
            lines=[
                {
                    "content": "Cell Structure",
                    "polygon": _box(32, 9, 288, 27),
                    "spans": [{"offset": 0, "length": 14}],
                }
            ]
        )
    ]

    blocks = _engine().recognise((_page(),)).pages[0].blocks

    assert [block.text for block in blocks] == ["Cell Structure"]
    assert blocks[0].bbox is not None


def test_a_service_warning_travels_as_a_code_rather_than_as_its_prose(
    service: _Service,
) -> None:
    """§21.1 keeps third-party text out of anything durable, and `ParsedDocument.warnings` is
    written to the ingestion log."""
    service.results = [
        _analysis(warnings=[{"code": "InvalidPage", "message": "Page 1 could not be rotated."}])
    ]

    document = _engine().recognise((_page(),))

    assert document.warnings == ("InvalidPage",)


def test_the_same_warning_on_every_page_is_one_line_not_three_hundred(
    service: _Service,
) -> None:
    """A scanned book is hundreds of pages, and a warning the service raises on each of them is
    one fact about the document."""
    repeated = [{"code": "InvalidPage", "message": "..."}]
    service.results = [_analysis(warnings=repeated) for _ in range(3)]

    document = _engine().recognise((_page(1), _page(2), _page(3)))

    assert document.warnings == ("InvalidPage",)


# ----------------------------------------------------------------------- the failures ---


def test_an_analysis_that_did_not_finish_is_a_failure_and_not_a_blank_page(
    service: _Service,
) -> None:
    """The SDK's `result(timeout=...)` is not a deadline that raises.

    It joins its polling thread with that timeout and then returns whatever resource it has,
    which for an unfinished analysis deserialises into an `AnalyzeResult` with no pages.
    Unguarded, a hung request would enter a scanned book as a blank page — a lie about a page
    that was never read, and the kind that nothing downstream can detect.
    """
    service.results = [_analysis()]
    service.finishes = False

    with pytest.raises(DocumentParseError, match="did not finish"):
        _engine().recognise((_page(),))


def test_the_analysis_deadline_is_the_one_the_engine_was_given(service: _Service) -> None:
    """A ceiling so a worker thread is not held by a request the service will never answer."""
    service.results = [_analysis()]

    _engine(timeout_seconds=12.5).recognise((_page(),))

    assert service.poller.timeout == 12.5


def test_a_service_failure_never_carries_its_own_message(service: _Service) -> None:
    """§21.1. The status code is kept because it is what separates an expired key from a
    throttled account from a page the service refused; the provider's prose is not."""
    failure = HttpResponseError(message="Invalid subscription key abcd1234 for eastus")
    failure.status_code = 401
    service.results = [failure]

    with pytest.raises(DocumentParseError) as raised:
        _engine().recognise((_page(),))

    assert "401" in str(raised.value)
    assert "HttpResponseError" in str(raised.value)
    assert "abcd1234" not in str(raised.value)
    assert raised.value.engine == AZURE_DOCUMENT_INTELLIGENCE_ENGINE


def test_a_malformed_credential_fails_the_parse_rather_than_the_process(
    service: _Service,
) -> None:
    """A key that is set but malformed passes `available()` and fails on first use.

    Converted to a `DocumentParseError` so it ends as an honest `failed` ingest status rather
    than a job that retries forever, and the message names `INGESTION_OCR_API_KEY` and never
    what was in it (§21.1).
    """
    engine = _engine(credential=_credential(["not a well formed key"]))

    with pytest.raises(DocumentParseError) as raised:
        engine.recognise((_page(),))

    assert "INGESTION_OCR_API_KEY" in str(raised.value)
    assert "not a well formed key" not in str(raised.value)


def test_the_client_leaves_retrying_to_the_engine(service: _Service) -> None:
    """azure-core's default policy waits out any `Retry-After` uncapped, inside a seven-day
    operation timeout. Left on, it holds a worker for as long as the service asks — which is
    how a batch run sat at zero CPU for tens of minutes. The engine owns the wait instead."""
    _engine().recognise((_page(),))

    assert service.constructed[0]["retry_total"] == 0


def test_a_throttled_page_waits_as_long_as_the_service_asks_and_is_then_read(
    service: _Service, clock: _Clock
) -> None:
    """Throttling is the ordinary state of a busy tier, not a failure: wait what was asked,
    then read the page."""
    service.results = [
        _refused(429, {"Retry-After": "7"}),
        _analysis(
            paragraphs=[{"content": "Cell Structure", "spans": [{"offset": 0, "length": 14}]}]
        ),
    ]

    document = _engine().recognise((_page(),))

    assert clock.slept == [7.0]
    assert len(service.calls) == 2
    assert document.text == "Cell Structure"


def test_a_wait_in_milliseconds_is_read_as_milliseconds(service: _Service, clock: _Clock) -> None:
    service.results = [_refused(429, {"retry-after-ms": "2500"}), _analysis()]

    _engine().recognise((_page(),))

    assert clock.slept == [2.5]


def test_a_wait_stated_as_an_http_date_is_obeyed(service: _Service, clock: _Clock) -> None:
    """RFC 9110 permits `Retry-After` as an HTTP-date as well as a delta, and a date used to be
    read as no stated wait — so the service named an instant to come back and the client backed
    off instead. It is read by the project's own parser rather than by a second one written
    beside the millisecond headers, which is why the date form is understood here at all."""
    when = datetime.now(UTC) + timedelta(seconds=7)
    service.results = [
        _refused(429, {"Retry-After": format_datetime(when, usegmt=True)}),
        _analysis(),
    ]

    _engine().recognise((_page(),))

    # An HTTP-date carries whole seconds and the clock reading it is real, so the wait taken is
    # the named instant less the sub-second part the format cannot carry. The fact worth holding
    # is that the date was obeyed at all, not a sub-second equality no date form can express.
    assert 6.0 <= clock.slept[0] <= 7.0


def test_a_malformed_millisecond_header_does_not_hide_a_stated_wait(
    service: _Service, clock: _Clock
) -> None:
    """The millisecond headers are asked first because they are Azure's own and the more
    precise. One that was present but unreadable ended the search, discarding a `Retry-After`
    that was perfectly readable beside it."""
    service.results = [_refused(429, {"retry-after-ms": "soon", "Retry-After": "7"}), _analysis()]

    _engine().recognise((_page(),))

    assert clock.slept == [7.0]


def test_a_retry_after_date_already_elapsed_backs_off_rather_than_firing_at_once(
    service: _Service, clock: _Clock
) -> None:
    """A date in the past names no wait ahead of it, and the shared parser reads it that way
    everywhere in the project: the answer is the bounded backoff, never an immediate retry at a
    host that asked to be left alone."""
    when = datetime.now(UTC) - timedelta(seconds=5)
    service.results = [
        _refused(429, {"Retry-After": format_datetime(when, usegmt=True)}),
        _analysis(),
    ]

    _engine().recognise((_page(),))

    assert clock.slept == [1.0]


def test_a_wait_beyond_the_deadline_fails_now_rather_than_holding_the_worker(
    service: _Service, clock: _Clock
) -> None:
    """The defect itself. A free tier answers with an hour's `Retry-After`; the page fails at
    once, naming the status, and nothing sleeps — the ingest ends honestly `failed` instead of
    a worker that looks alive and does nothing."""
    service.results = [_refused(429, {"Retry-After": "3600"})]

    with pytest.raises(DocumentParseError) as raised:
        _engine(timeout_seconds=180).recognise((_page(),))

    assert clock.slept == []
    assert len(service.calls) == 1
    assert "429" in str(raised.value)
    assert "rate limit" not in str(raised.value)


def test_throttling_that_states_no_wait_backs_off_and_still_ends_at_the_deadline(
    service: _Service, clock: _Clock
) -> None:
    service.results = [_refused(503) for _ in range(50)]

    with pytest.raises(DocumentParseError, match="503"):
        _engine(timeout_seconds=30).recognise((_page(),))

    assert clock.slept[:3] == [1.0, 2.0, 4.0]
    assert sum(clock.slept) < 30


def test_a_refusal_waiting_cannot_fix_is_not_retried(service: _Service, clock: _Clock) -> None:
    """A bad key is the same bad key on the next attempt; retrying it only delays the failure."""
    service.results = [_refused(401, {"Retry-After": "5"})]

    with pytest.raises(DocumentParseError, match="401"):
        _engine().recognise((_page(),))

    assert len(service.calls) == 1
    assert clock.slept == []


def test_time_spent_throttled_comes_out_of_the_polling_budget(
    service: _Service, clock: _Clock
) -> None:
    """One deadline per page, not one per phase — otherwise a throttled page could take its
    whole budget waiting and then its whole budget again polling."""
    service.results = [_refused(429, {"Retry-After": "20"}), _analysis()]

    _engine(timeout_seconds=60).recognise((_page(),))

    assert service.poller.timeout == 40.0


def test_a_transport_failure_is_the_document_s_problem_and_not_a_crash(
    service: _Service,
) -> None:
    """`DocumentParseError` ends as an honest `failed` ingest status; an unhandled
    `AzureError` would end as a 500 nobody can explain."""
    failure = ServiceRequestError(message="connection to eastus timed out")
    service.results = [failure] * azure_ocr.PAGE_ATTEMPTS

    with pytest.raises(DocumentParseError, match="ServiceRequestError"):
        _engine().recognise((_page(),))

    assert len(service.calls) == azure_ocr.PAGE_ATTEMPTS


@pytest.mark.parametrize(
    ("failure", "service_at_fault"),
    [
        (ServiceRequestError(message="no such host eulen-ocr.test"), True),
        (_refused(401), True),
        (_refused(403), True),
        (_refused(404), True),
        (_refused(429, {"Retry-After": "3600"}), True),
        (_refused(500), True),
        (_refused(402), True),
        (_refused(405), True),
        (_refused(410), True),
        (_answered(400, "InvalidRequest", "NotSupportedApiVersion"), True),
        (_answered(400, "InvalidRequest", "InvalidContentDimensions"), False),
    ],
)
def test_an_operator_is_told_when_the_service_is_at_fault_and_not_when_a_page_is(
    service: _Service,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    service_at_fault: bool,
) -> None:
    """One error a document, which is what alerts (§25.3), and it names no host. A page the
    service will not read is that page's problem and wakes nobody."""
    service.results = [failure] * 50

    with pytest.raises(DocumentParseError) as raised:
        _engine(concurrency=1, timeout_seconds=30).recognise((_page(1), _page(2)))

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert isinstance(raised.value, OcrServiceError) is service_at_fault
    assert [record.message for record in errors] == [SERVICE_DOWN] * service_at_fault
    assert "eulen-ocr" not in str([vars(record) for record in errors])


@pytest.mark.parametrize(
    ("stated", "service_at_fault"),
    [
        (("InternalServerError",), True),
        (("InvalidRequest", "InvalidContent"), False),
        (("InvalidRequest", "UnsupportedContent"), False),
    ],
)
def test_an_analysis_that_was_accepted_and_then_failed_is_judged_by_what_the_service_says_of_it(
    service: _Service,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    stated: tuple[str, ...],
    service_at_fault: bool,
) -> None:
    """It arrives as a failure whose status is 200, so the status says nothing: the service's own
    fault is tried again and alerts, and a page it cannot read does neither."""

    def failed(self: _Poller, timeout: float | None = None) -> None:
        raise _answered(200, *stated)

    monkeypatch.setattr(_Poller, "result", failed)

    with pytest.raises(DocumentParseError) as raised:
        _engine().recognise((_page(),))

    assert isinstance(raised.value, OcrServiceError) is service_at_fault
    assert len(service.calls) == (azure_ocr.PAGE_ATTEMPTS if service_at_fault else 1)
    assert raised.value.estimated_units == len(service.calls)
    assert (SERVICE_DOWN in caplog.messages) is service_at_fault


class _Wire(HTTPAdapter):
    """The service's answers as bytes, beneath the real SDK."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__()
        self.status, self.body, self.asked = status, body, 0

    def send(self, request: requests.PreparedRequest, *_: Any, **__: Any) -> requests.Response:
        self.asked += 1
        raw = urllib3.HTTPResponse(
            io.BytesIO(self.body.encode()), status=self.status, preload_content=False
        )
        return self.build_response(request, raw)


@pytest.mark.parametrize(
    ("status", "body", "service_at_fault", "asked"),
    [
        (503, "<html>Service Unavailable</html>", True, 3),
        (403, "", True, 3),
        (400, '{"error": {"code": "InvalidRequest", "message": "prose"}}', True, 1),
        (400, '{"error": {"code": "InvalidArgument", "message": "prose"}}', True, 1),
        (415, '{"error": {"code": "UnsupportedMediaType", "message": "prose"}}', True, 1),
        (
            400,
            '{"error": {"code": "InvalidRequest", "message": "prose", '
            '"innererror": {"code": "InvalidContent", "message": "prose"}}}',
            False,
            1,
        ),
    ],
    ids=["gateway-page", "empty", "bare-request", "bare-argument", "media-type", "bad-image"],
)
def test_what_the_sdk_makes_of_an_answer_is_blamed_on_the_page_only_where_the_service_does(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: str,
    service_at_fault: bool,
    asked: int,
) -> None:
    """Through the SDK itself, whose own objects these are. A gateway answers in HTML or with
    nothing, which the SDK fails to parse: an answer lost, so it is asked for again and each
    submission may have been billed (§32.110)."""
    wire = _Wire(status, body)
    session = requests.Session()
    session.mount("https://", wire)
    monkeypatch.setattr(
        sdk,
        "DocumentIntelligenceClient",
        partial(
            sdk.DocumentIntelligenceClient,
            transport=RequestsTransport(session=session, session_owner=False),
        ),
    )

    with pytest.raises(DocumentParseError) as raised:
        _engine().recognise((_page(),))

    assert isinstance(raised.value, OcrServiceError) is service_at_fault
    assert (SERVICE_DOWN in caplog.messages) is service_at_fault
    assert wire.asked == asked
    assert raised.value.estimated_units == (asked if asked > 1 else 0)
    assert "prose" not in raised.value.reason


def test_a_fault_of_our_own_is_not_taken_for_the_services(
    service: _Service, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise ValueError("a defect")

    monkeypatch.setattr(AzureDocumentIntelligenceEngine, "_request", broken)

    with pytest.raises(ValueError, match="a defect"):
        _engine().recognise((_page(),))

    assert service.calls == []
    assert SERVICE_DOWN not in caplog.messages


def test_a_key_that_is_not_a_key_and_an_answer_that_never_comes_are_the_services_failure(
    service: _Service,
) -> None:
    with pytest.raises(OcrServiceError):
        _engine(credential=_credential(["not a well formed key"])).recognise((_page(),))

    service.finishes = False
    with pytest.raises(OcrServiceError):
        _engine().recognise((_page(),))


def test_a_dropped_connection_is_tried_again_and_the_page_is_read(
    service: _Service, clock: _Clock
) -> None:
    """A transient failure is not a verdict on the page. One dropped connection in a
    three-hundred-page scan used to fail, and re-bill, the whole book."""
    service.results = [ServiceRequestError(message="reset"), _analysis()]

    document = _engine().recognise((_page(),))

    assert len(service.calls) == 2
    assert [page.number for page in document.pages] == [1]
    assert clock.slept == [2.0]


def test_a_server_error_is_tried_again_but_a_client_error_is_not(
    service: _Service, clock: _Clock
) -> None:
    service.results = [_refused(502), _analysis()]
    _engine().recognise((_page(),))
    assert len(service.calls) == 2

    service.calls.clear()
    service.results = [_refused(400)]
    with pytest.raises(DocumentParseError, match="400"):
        _engine().recognise((_page(),))
    assert len(service.calls) == 1


def test_pages_are_read_by_a_pool_and_returned_in_page_order(service: _Service) -> None:
    """Four at a time by default; the document is the same document whichever page finished
    first."""
    pages = tuple(_page(number) for number in (7, 3, 9, 1, 5))
    service.results = [_analysis() for _ in pages]

    document = _engine(concurrency=3).recognise(pages)

    assert len(service.calls) == 5
    assert [page.number for page in document.pages] == [7, 3, 9, 1, 5]


def test_the_pool_never_exceeds_the_concurrency_it_was_given(
    service: _Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    live = 0
    peak = 0
    lock = threading.Lock()
    original = service.begin_analyze_document

    def counted(model_id: str, body: Any, **kwargs: Any) -> _Poller:
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        try:
            return original(model_id, body, **kwargs)
        finally:
            with lock:
                live -= 1

    monkeypatch.setattr(service, "begin_analyze_document", counted)

    _engine(concurrency=2).recognise(tuple(_page(number) for number in range(1, 9)))

    assert peak <= 2


def test_a_failure_reports_the_pages_the_service_had_already_billed(service: _Service) -> None:
    """A hosted service does not refund the pages it read before the one that failed. With one
    worker the order is fixed: two read, then a refusal."""
    service.results = [_analysis(), _analysis(), _refused(401)]

    with pytest.raises(DocumentParseError) as failure:
        _engine(concurrency=1).recognise((_page(1), _page(2), _page(3), _page(4)))

    assert failure.value.billed_units == 2
    assert failure.value.engine == AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert "401" in str(failure.value)


def test_a_failure_before_any_page_was_read_bills_nothing(service: _Service) -> None:
    service.results = [_refused(401)]

    with pytest.raises(DocumentParseError) as failure:
        _engine().recognise((_page(),))

    assert failure.value.billed_units == 0


def test_the_shared_client_is_built_once_however_many_pages_race_for_it(
    service: _Service,
) -> None:
    _engine(concurrency=4).recognise(tuple(_page(number) for number in range(1, 9)))

    assert len(service.constructed) == 1


# ----------------------------------------------------------------- checkpoint and recovery ---


class _Hooks:
    """What a checkpoint would be told, recorded — and what it would answer on `resume`."""

    def __init__(self, resume: dict[int, str] | None = None) -> None:
        self.resume_with = resume or {}
        self.submitted_ids: list[tuple[int, str]] = []
        self.completed_pages: list[tuple[int, PageOutcome]] = []
        self.order: list[str] = []

    def resume(self, image: PageImage) -> str | None:
        return self.resume_with.get(image.number)

    def submitted(self, image: PageImage, operation_id: str) -> None:
        self.order.append(f"submitted:{image.number}")
        self.submitted_ids.append((image.number, operation_id))

    def completed(self, image: PageImage, outcome: PageOutcome) -> None:
        self.order.append(f"completed:{image.number}")
        self.completed_pages.append((image.number, outcome))


class _NamedPoller(_Poller):
    """A poller that names its analysis, as the SDK's `AnalyzeDocumentLROPoller.details` does."""

    def __init__(self, result: AnalyzeResult, operation_id: str) -> None:
        super().__init__(result)
        self.details = {"operation_id": operation_id}


class _Reply:
    def __init__(self, status_code: int, body: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._body = body or {}

    def json(self) -> dict[str, Any]:
        return self._body


class _Collecting(_Service):
    """A service that also answers a lookup by analysis id."""

    def __init__(self, results: list[AnalyzeResult | Exception]) -> None:
        super().__init__(results)
        self.lookups: list[str] = []
        self.replies: list[_Reply] = []

    def send_request(self, request: Any) -> _Reply:
        self.lookups.append(request.url)
        return self.replies.pop(0) if self.replies else _Reply(404)

    def begin_analyze_document(self, model_id: str, body: Any, **kwargs: Any) -> _Poller:
        poller = super().begin_analyze_document(model_id, body, **kwargs)
        named = _NamedPoller(poller._result, f"op-{len(self.calls)}")
        self.poller = named
        return named


@pytest.fixture
def collecting(monkeypatch: pytest.MonkeyPatch) -> _Collecting:
    stub = _Collecting([])
    monkeypatch.setattr(sdk, "DocumentIntelligenceClient", stub.factory)
    return stub


def test_the_fingerprint_names_engine_model_api_version_and_mapping() -> None:
    fingerprint = _engine().checkpoint_fingerprint

    assert fingerprint == (
        f"{AZURE_DOCUMENT_INTELLIGENCE_ENGINE}|{ANALYSIS_MODEL}|{API_VERSION}"
        f"|map{azure_ocr.RESULT_MAPPING_VERSION}"
    )


def test_a_page_is_recorded_as_submitted_and_then_as_completed(collecting: _Collecting) -> None:
    """In that order: the id first, so a worker that dies while the service reads the page
    leaves something to collect; the reading second, so the page survives the service's
    retention."""
    collecting.results = [_analysis()]
    hooks = _Hooks()

    _engine().recognise_stream((_page(1),), hooks=hooks)

    assert hooks.order == ["submitted:1", "completed:1"]
    assert hooks.submitted_ids == [(1, "op-1")]
    [(number, outcome)] = hooks.completed_pages
    assert (number, outcome.page.number) == (1, 1)


def test_a_poller_that_names_no_analysis_still_reads_and_checkpoints_the_page(
    service: _Service,
) -> None:
    service.results = [_analysis()]
    hooks = _Hooks()

    document = _engine().recognise_stream((_page(1),), hooks=hooks)

    assert hooks.submitted_ids == []
    assert [number for number, _ in hooks.completed_pages] == [1]
    assert len(document.pages) == 1


def test_a_page_with_a_recorded_analysis_is_collected_and_not_submitted_again(
    collecting: _Collecting,
) -> None:
    """The service finished the page while the worker was dying. It was billed when it finished;
    asking for the result costs nothing, and submitting the page again would be the second
    bill."""
    collecting.replies = [_Reply(200, {"status": "succeeded", "analyzeResult": dict(_analysis())})]
    hooks = _Hooks(resume={1: "op-previous"})

    document = _engine().recognise_stream((_page(1),), hooks=hooks)

    assert collecting.calls == []  # nothing was submitted
    assert len(collecting.lookups) == 1
    assert "/documentModels/prebuilt-layout/analyzeResults/op-previous" in collecting.lookups[0]
    assert f"api-version={API_VERSION}" in collecting.lookups[0]
    assert [number for number, _ in hooks.completed_pages] == [1]
    assert document.pages[0].number == 1


def test_an_analysis_still_running_is_waited_for_within_the_pages_deadline(
    collecting: _Collecting, clock: _Clock
) -> None:
    collecting.replies = [
        _Reply(200, {"status": "running"}),
        _Reply(200, {"status": "running"}),
        _Reply(200, {"status": "succeeded", "analyzeResult": dict(_analysis())}),
    ]

    _engine().recognise_stream((_page(1),), hooks=_Hooks(resume={1: "op-previous"}))

    assert collecting.calls == []
    assert clock.slept == [azure_ocr.RESULT_POLL_SECONDS] * 2


@pytest.mark.parametrize(
    "reply",
    [
        _Reply(404),
        _Reply(401),
        _Reply(200, {"status": "failed"}),
        _Reply(200, {"status": "succeeded", "analyzeResult": None}),
    ],
    ids=["forgotten", "refused", "failed", "empty"],
)
def test_an_analysis_that_cannot_be_collected_is_read_again_as_if_nothing_was_recorded(
    collecting: _Collecting, reply: _Reply
) -> None:
    """Recovery is a hint, never a promise: the fallback is the behaviour without a
    checkpoint."""
    collecting.replies = [reply]
    collecting.results = [_analysis()]
    hooks = _Hooks(resume={1: "op-previous"})

    document = _engine().recognise_stream((_page(1),), hooks=hooks)

    assert len(collecting.calls) == 1
    assert document.pages[0].number == 1
    assert hooks.order == ["submitted:1", "completed:1"]


def test_an_analysis_that_never_finishes_is_not_waited_for_past_the_deadline(
    collecting: _Collecting, clock: _Clock
) -> None:
    collecting.replies = [_Reply(200, {"status": "running"}) for _ in range(500)]
    collecting.results = [_analysis()]

    _engine(timeout_seconds=10).recognise_stream(
        (_page(1),), hooks=_Hooks(resume={1: "op-previous"})
    )

    assert sum(clock.slept) < 10
    assert len(collecting.calls) == 1  # then the page was read again


def test_the_plain_call_neither_looks_up_nor_records_anything(collecting: _Collecting) -> None:
    collecting.results = [_analysis()]

    _engine().recognise((_page(1),))

    assert collecting.lookups == []


def test_a_recovered_page_counts_as_billed_when_a_later_page_fails(
    collecting: _Collecting,
) -> None:
    """It was billed by the earlier run that submitted it — but that run never recorded it, so
    this is where the spend is filed, once."""
    collecting.replies = [_Reply(200, {"status": "succeeded", "analyzeResult": dict(_analysis())})]
    collecting.results = [_refused(401)]

    with pytest.raises(DocumentParseError) as failure:
        _engine(concurrency=1).recognise_stream(
            (_page(1), _page(2)), hooks=_Hooks(resume={1: "op-previous"})
        )

    assert failure.value.billed_units == 1


# ---------------------------------------- what an analysis may have cost (§32.110) ---


def test_a_server_error_before_the_answer_is_counted_as_an_unconfirmed_page(
    service: _Service,
) -> None:
    """The service does not say whether an analysis a `5xx` ended is billed: counted."""
    service.results = [_refused(503), _analysis()]

    read = _engine().recognise((_page(),))

    assert len(read.pages) == 1
    assert read.estimated_ocr_pages == 1


def test_a_throttled_page_is_not_counted_because_nothing_ran(service: _Service) -> None:
    service.results = [_refused(429, {"Retry-After": "1"}), _analysis()]

    read = _engine().recognise((_page(),))

    assert read.estimated_ocr_pages == 0


def test_an_accepted_analysis_nobody_read_is_counted_on_the_failure(service: _Service) -> None:
    """It was accepted, so it finishes and is billed whether or not it is read."""
    service.results = [_analysis()]
    service.finishes = False

    with pytest.raises(DocumentParseError, match="did not finish") as failure:
        _engine().recognise((_page(),))

    assert failure.value.estimated_units == 1
    assert failure.value.billed_units == 0
