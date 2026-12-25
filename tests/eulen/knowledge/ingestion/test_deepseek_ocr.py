"""DeepSeek's OCR API as an OCR engine: what a page's raw output becomes, and how it fails.

The service is never reached: the HTTP client is replaced by one over a mock transport, so
what is asserted is the request this engine builds and what it makes of each documented answer.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from eulen.knowledge.ingestion import deepseek_ocr
from eulen.knowledge.ingestion.deepseek_ocr import DeepSeekOcrEngine, blocks_of
from eulen.knowledge.ingestion.parsers import BlockKind, DocumentParseError, PageImage
from tests.eulen.knowledge.ingestion.conftest import png

BAR = chr(0xFF5C)
WIDTH, HEIGHT = 400, 200
ENDPOINT = "https://api.deepseek.com/v1/tools/ocr"


def region(reference: str, box: str) -> str:
    return f"<{BAR}ref{BAR}>{reference}<{BAR}/ref{BAR}><{BAR}box{BAR}>{box}<{BAR}/box{BAR}>"


def page(number: int = 1) -> PageImage:
    return PageImage(
        number=number, content=png(width=WIDTH, height=HEIGHT), width=WIDTH, height=HEIGHT
    )


def test_each_region_becomes_a_block_on_its_rectangle() -> None:
    text = (
        region("title", "[[100, 50, 900, 150]]")
        + "\n# Cell Structure\n"
        + region("text", "[[100, 200, 900, 400]]")
        + "\nThe mitochondrion is the site of respiration.\n"
    )

    heading, body = blocks_of(text, page())

    assert heading.text == "# Cell Structure"
    assert heading.kind is BlockKind.HEADING
    assert body.text == "The mitochondrion is the site of respiration."
    assert body.kind is BlockKind.TEXT
    assert body.page == 1
    assert body.bbox is not None
    assert body.bbox.left == pytest.approx(0.1)
    assert body.bbox.top == pytest.approx(0.2)
    assert body.bbox.width == pytest.approx(0.8)
    assert body.bbox.height == pytest.approx(0.2)


def test_a_region_with_no_text_after_it_reads_its_reference() -> None:
    """A layout that puts the reading inside the `ref` marker is read the same way."""
    text = region("الخلية وحدة الحياة", "[[0, 0, 1000, 500]]") + region(
        "Second line", "[[0, 500, 1000, 1000]]"
    )

    first, second = blocks_of(text, page())

    assert (first.text, second.text) == ("الخلية وحدة الحياة", "Second line")
    assert first.kind is BlockKind.TEXT
    assert second.bbox is not None and second.bbox.top == pytest.approx(0.5)


def test_a_region_of_several_boxes_is_their_union() -> None:
    (block,) = blocks_of(
        region("text", "[[100, 100, 300, 200], [500, 300, 900, 400]]") + "x", page()
    )

    assert block.bbox is not None
    assert block.bbox.left == pytest.approx(0.1)
    assert block.bbox.top == pytest.approx(0.1)
    assert block.bbox.width == pytest.approx(0.8)
    assert block.bbox.height == pytest.approx(0.3)


def test_text_outside_every_region_is_kept_without_a_rectangle() -> None:
    (plain,) = blocks_of("Extracted directly, with no markers.", page())
    leading, body = blocks_of("Before. " + region("text", "[[0, 0, 10, 10]]") + "After.", page())

    assert plain.text == "Extracted directly, with no markers." and plain.bbox is None
    assert plain.page is None
    assert leading.text == "Before." and leading.bbox is None
    assert body.text == "After."


def test_a_region_that_never_got_its_box_keeps_its_text() -> None:
    boxless = f"<{BAR}ref{BAR}>title<{BAR}/ref{BAR}>\nCell Structure\n"

    leading, body = blocks_of(
        boxless + region("text", "[[0, 0, 10, 10]]") + "The cell divides.", page()
    )

    assert "Cell Structure" in leading.text and leading.bbox is None
    assert body.text == "The cell divides." and body.bbox is not None


def test_regions_left_open_are_read_at_once() -> None:
    started = time.thread_time()

    blocks_of(f"<{BAR}ref{BAR}>text<{BAR}/ref{BAR}><{BAR}box{BAR}>[" * 600, page())

    assert time.thread_time() - started < 1


def test_an_empty_page_has_no_blocks() -> None:
    assert blocks_of("", page()) == ()
    assert blocks_of(region("", "[[0, 0, 10, 10]]"), page()) == ()


Handler = Callable[[httpx2.Request], httpx2.Response]


def engine_over(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> DeepSeekOcrEngine:
    original = httpx2.Client

    def client(**options: Any) -> httpx2.Client:
        return original(transport=httpx2.MockTransport(handler), **options)

    monkeypatch.setattr(httpx2, "Client", client)
    monkeypatch.setattr(deepseek_ocr, "BACKOFF_SECONDS", 0.0)
    return DeepSeekOcrEngine(endpoint=ENDPOINT, api_key="chat")


def result(text: str, *, finish_reason: str = "stop") -> httpx2.Response:
    return httpx2.Response(
        200,
        content=(
            "\n\n"
            '{"object": "ocr.result", "page_count": 1, "pages": [{"index": 0, "text": '
            + json.dumps(text)
            + f', "finish_reason": "{finish_reason}"'
            + "}]}"
        ).encode(),
    )


def test_each_page_is_sent_alone_as_its_png_and_billed_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx2.Request] = []

    def handler(sent: httpx2.Request) -> httpx2.Response:
        seen.append(sent)
        return result(region("text", "[[0, 0, 1000, 1000]]") + "A page.")

    engine = engine_over(monkeypatch, handler)
    document = engine.recognise((page(1), page(2)), language="ar")

    assert [parsed.number for parsed in document.pages] == [1, 2]
    assert document.engine == "deepseek-ocr" and not document.born_digital
    assert len(seen) == 2
    assert seen[0].headers["Authorization"] == "Bearer chat"
    assert b'name="purpose"' in seen[0].content and b"text_recognition" in seen[0].content
    assert b"image/png" in seen[0].content
    assert engine.cost_usd == pytest.approx(2 * 0.000225)


def test_a_busy_service_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [httpx2.Response(503), httpx2.Response(429), result("Read.")]
    engine = engine_over(monkeypatch, lambda sent: answers.pop(0))

    (parsed,) = engine.recognise((page(),)).pages

    assert parsed.blocks[0].text == "Read."


def test_a_failed_recognition_ends_the_document_and_carries_the_pages_billed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `200` carrying an error object is a recognition that failed, and is not billed."""

    def handler(sent: httpx2.Request) -> httpx2.Response:
        if b"page-2.png" in sent.content:
            return httpx2.Response(
                200,
                json={
                    "error": {
                        "message": "OCR did not finish in time",
                        "code": "gateway_timeout_error",
                    }
                },
            )
        return result("Fine.")

    engine = engine_over(monkeypatch, handler)

    with pytest.raises(DocumentParseError) as raised:
        engine.recognise((page(1), page(2)))

    assert raised.value.reason == "gateway_timeout_error"
    assert raised.value.billed_units == 1
    assert engine.cost_usd == pytest.approx(0.000225)


def test_a_refused_upload_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def handler(sent: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(413)

    with pytest.raises(DocumentParseError, match="HTTP 413"):
        engine_over(monkeypatch, handler).recognise((page(),))

    assert len(calls) == 1


def test_an_unconfigured_engine_is_unavailable() -> None:
    assert not DeepSeekOcrEngine(endpoint=ENDPOINT, api_key=None).available()
    assert not DeepSeekOcrEngine(endpoint="", api_key="chat").available()
    assert DeepSeekOcrEngine(endpoint=ENDPOINT, api_key="chat").available()
