"""§10.3.4's other bake-off candidates, behind the one protocol that makes them comparable.

**What matters here is substitutability, not recognition quality.** How well an engine reads
is the bake-off's question and it needs a corpus to answer; what these tests hold is that each
candidate is a genuine `OcrEngine` — same protocol, same `ParsedDocument`, same coordinate
space, same honest unavailability — so the harness compares engines rather than adapters and a
winner is adopted by changing `INGESTION_OCR_ENGINE` and nothing else.

The hosted candidate carries the one thing the local ones cannot: a per-page price. §18.9
Group C names book-library OCR the largest single item on the platform-cost register, so an
adapter that lost the provider's reported cost would make the comparison unaffordable to
judge.
"""

from __future__ import annotations

import base64
import json
import sys
import types

import httpx
import pytest

from eulen.inference.client import CredentialReference
from eulen.knowledge.ingestion.candidates import (
    EASYOCR_ENGINE,
    OCR_INSTRUCTION,
    PADDLEOCR_ENGINE,
    PADDLEOCR_VL_ENGINE,
    PADDLEOCR_VL_MODEL,
    EasyOcrEngine,
    HostedVlmEngine,
    PaddleOcrEngine,
)
from eulen.knowledge.ingestion.parsers import DocumentParseError, OcrEngine, PageImage
from tests.eulen.knowledge.ingestion.conftest import png


def _credential() -> CredentialReference:
    return CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: "k" * 32)


def _page() -> PageImage:
    return PageImage(number=1, content=png(width=320, height=90), width=320, height=90)


# ------------------------------------------------------------------ the protocol ---


@pytest.mark.parametrize(
    "engine",
    [EasyOcrEngine(), PaddleOcrEngine(), HostedVlmEngine(base_url=None, credential=_credential())],
    ids=[EASYOCR_ENGINE, PADDLEOCR_ENGINE, PADDLEOCR_VL_ENGINE],
)
def test_every_candidate_satisfies_the_engine_protocol(engine: object) -> None:
    """The property that makes a bake-off a comparison rather than three experiments."""
    assert isinstance(engine, OcrEngine)


@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        (EasyOcrEngine(), EASYOCR_ENGINE),
        (PaddleOcrEngine(), PADDLEOCR_ENGINE),
        (HostedVlmEngine(base_url=None, credential=_credential()), PADDLEOCR_VL_ENGINE),
    ],
)
def test_each_candidate_names_itself_stably(engine: OcrEngine, expected: str) -> None:
    """`corpus_documents.parse_engine` stores this, and §10.3.4's per-engine attribution reads
    it back. A name that moved would orphan every row written under the old one."""
    assert engine.name == expected


@pytest.mark.parametrize(
    "engine",
    [EasyOcrEngine(), PaddleOcrEngine(), HostedVlmEngine(base_url=None, credential=_credential())],
    ids=[EASYOCR_ENGINE, PADDLEOCR_ENGINE, PADDLEOCR_VL_ENGINE],
)
def test_no_candidate_claims_handwriting_by_default(engine: OcrEngine) -> None:
    """§7.6 makes handwriting a distinct capability and §10.3.4 makes the gate score it.

    Until a run says otherwise the answer is no — for a challenger exactly as for the
    incumbent, because a candidate that self-declared the capability would win a comparison
    on an assertion rather than on a measurement.
    """
    assert not engine.handles_handwriting()


# ------------------------------------------------------------- honest availability ---


def test_the_hosted_candidate_needs_an_endpoint() -> None:
    """§32.44: configuration is not availability, and an unset endpoint is not a broken
    engine."""
    assert not HostedVlmEngine(base_url=None, credential=_credential()).available()
    assert HostedVlmEngine(
        base_url="https://inference.test/v1", credential=_credential()
    ).available()


def test_the_hosted_candidate_targets_the_checkpoint_the_architecture_names() -> None:
    """§10.3.4 calls `PaddleOCR-VL` the only model examined with a published, quantified
    Arabic document-parsing number."""
    assert PADDLEOCR_VL_MODEL == "PaddlePaddle/PaddleOCR-VL-0.9B"


# --------------------------------------------------------------- the hosted engine ---


def test_the_hosted_engine_reads_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Cell Structure\nThe mitochondrion."}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 12, "estimated_cost": 0.001},
            },
        )

    monkeypatch.setattr(httpx, "post", _posting(answer))
    engine = HostedVlmEngine(base_url="https://inference.test/v1", credential=_credential())

    document = engine.recognise((_page(),), language="ar")

    assert document.engine == PADDLEOCR_VL_ENGINE
    assert not document.born_digital
    assert [block.text for block in document.blocks] == [
        "Cell Structure",
        "The mitochondrion.",
    ]


def test_the_hosted_engine_records_what_it_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The number §18.9 Group C needs, taken from the provider rather than from a rate table
    that drifts."""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "text"}}],
                "usage": {
                    "prompt_tokens": 1200,
                    "completion_tokens": 400,
                    "estimated_cost": 0.00049,
                },
            },
        )

    monkeypatch.setattr(httpx, "post", _posting(answer))
    engine = HostedVlmEngine(base_url="https://inference.test/v1", credential=_credential())

    engine.recognise((_page(), _page()))

    assert engine.calls == 2
    assert engine.input_tokens == 2400
    assert engine.output_tokens == 800
    assert engine.cost_usd == pytest.approx(0.00098)


def test_the_page_is_sent_as_an_image_with_the_ocr_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page as a data URI, and the instruction the bake-off actually measured.

    The instruction is asserted rather than assumed because it is scoring apparatus: a terse
    `OCR:` let the model drift into describing degraded scans instead of transcribing them,
    and the wording below is what moved scanned-Arabic fidelity from 0.101 to 0.800. A change
    to it changes what every published report means.
    """
    captured: dict[str, object] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})

    monkeypatch.setattr(httpx, "post", _posting(answer))
    page = _page()

    HostedVlmEngine(base_url="https://inference.test/v1", credential=_credential()).recognise(
        (page,)
    )

    body = captured["body"]
    assert isinstance(body, dict)
    content = body["messages"][0]["content"]
    assert content[0]["type"] == "image_url"
    assert content[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert base64.b64decode(content[0]["image_url"]["url"].split(",", 1)[1]) == page.content
    assert content[1]["text"] == OCR_INSTRUCTION
    assert "Output only the transcription" in OCR_INSTRUCTION
    assert body["model"] == PADDLEOCR_VL_MODEL


def test_a_provider_failure_never_carries_its_own_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§21.1: a provider error can echo a credential, and conversations are retained
    indefinitely."""

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key sk-secret-value"}})

    monkeypatch.setattr(httpx, "post", _posting(refuse))

    with pytest.raises(DocumentParseError) as failure:
        HostedVlmEngine(base_url="https://inference.test/v1", credential=_credential()).recognise(
            (_page(),)
        )

    assert "sk-secret-value" not in str(failure.value)


def test_the_hosted_engine_produces_no_rectangles(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real difference from the local engines, and one the report has to show rather than
    paper over.

    §10.4's rectangle addressing is what `EULEN_UX_BLUEPRINT.md` §6.2's highlight depends on,
    so an engine that returns text without detections is not a drop-in replacement however
    well it reads.
    """

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "a line"}}]})

    monkeypatch.setattr(httpx, "post", _posting(answer))

    document = HostedVlmEngine(
        base_url="https://inference.test/v1", credential=_credential()
    ).recognise((_page(),))

    assert document.pages == ()
    assert all(block.page is None and block.bbox is None for block in document.blocks)


def _posting(handler: object) -> object:
    """`httpx.post` over a mock transport, so the adapter's own request assembly is exercised.

    The transport rather than the adapter is what is replaced — which is what §29.3 means by
    exercising a provider against a recorded fixture rather than against a stub of the code
    that calls it.
    """
    client = httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]

    def post(url: str, **kwargs: object) -> httpx.Response:
        return client.post(url, **kwargs)  # type: ignore[arg-type]

    return post


# ------------------------------------------------------------------ the local engines ---


@pytest.mark.skipif(not EasyOcrEngine().available(), reason="the bakeoff group is not installed")
def test_easyocr_reports_available_when_installed() -> None:
    assert EasyOcrEngine().available()


@pytest.mark.skipif(not PaddleOcrEngine().available(), reason="the bakeoff group is not installed")
def test_paddleocr_reports_available_when_installed() -> None:
    assert PaddleOcrEngine().available()


# ------------------------------------------------- the local engines, without the models ---
#
# **The recognition models are not what these exercise.** How well PP-OCR or CRAFT reads is
# `eval/ocr/acceptance-v1`'s question, and it needs a corpus and half an hour to answer. What
# is checked here is the half of each adapter Eulen actually wrote: a detector polygon in image
# pixels becoming the rectangle `corpus_chunks.bbox` stores, scores becoming a page confidence,
# and a library exception becoming a `DocumentParseError` rather than escaping. That code can
# break silently, and it is the only code in these modules a bake-off score would not catch.


def _library(monkeypatch: pytest.MonkeyPatch, name: str, **attributes: object) -> None:
    """Put a stand-in library in front of the real one for the duration of a test."""
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)


POLYGON = [[32, 9], [288, 9], [288, 27], [32, 27]]
"""A line across a 320x90 page: 32/320 from the left, 9/90 from the top."""


class _Reader:
    """EasyOCR's `Reader`, reduced to what the adapter uses."""

    def __init__(self, languages: list[str], gpu: bool = False, verbose: bool = True) -> None:
        self.languages = languages

    def readtext(self, array: object) -> list[tuple[object, str, float]]:
        return [(POLYGON, "Cell Structure", 0.9), (POLYGON, "   ", 0.4), (POLYGON, "notes", 0.7)]


class _Pipeline:
    """PaddleOCR's pipeline, reduced to what the adapter uses."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    def predict(self, array: object) -> list[dict[str, object]]:
        return [
            {
                "rec_texts": ["Cell Structure", "  ", "notes"],
                "rec_scores": [0.9, 0.4, 0.7],
                "rec_polys": [POLYGON, POLYGON, POLYGON],
            }
        ]


def test_easyocr_turns_detections_into_the_chunk_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """§10.4's rectangle, and the blank detection that must not become a chunk."""
    _library(monkeypatch, "easyocr", Reader=_Reader)

    document = EasyOcrEngine().recognise((_page(),), language="ar")

    assert document.engine == EASYOCR_ENGINE
    assert not document.born_digital
    page = document.pages[0]
    assert [block.text for block in page.blocks] == ["Cell Structure", "notes"]
    # The mean of the two detections that carried text. A blank detection is dropped before
    # it reaches the page score, which is the more defensible of the two behaviours the
    # candidates have — see the PaddleOCR case below, which averages it in.
    assert page.confidence == pytest.approx((0.9 + 0.7) / 2)
    box = page.blocks[0].bbox
    assert box is not None
    assert (box.left, box.width, box.top, box.height) == pytest.approx((0.1, 0.8, 0.1, 0.2))


def test_easyocr_reads_arabic_alongside_english(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its Arabic model is trained on the mixed script a real Arabic document carries — a DOI,
    a formula, an English title beside the Arabic one — so asking for Arabic alone would refuse
    the Latin runs §10.3.3's script check expects to see. One reader per script, built once."""
    built: list[list[str]] = []

    class Recording(_Reader):
        def __init__(self, languages: list[str], gpu: bool = False, verbose: bool = True) -> None:
            built.append(languages)
            super().__init__(languages, gpu, verbose)

    _library(monkeypatch, "easyocr", Reader=Recording)
    engine = EasyOcrEngine()

    engine.recognise((_page(),), language="ar-JO")
    engine.recognise((_page(),), language="en")
    engine.recognise((_page(),), language="ar")

    assert built == [["ar", "en"], ["en"]]


def test_easyocr_failure_is_the_document_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    class Exploding(_Reader):
        def readtext(self, array: object) -> list[tuple[object, str, float]]:
            raise RuntimeError("the model is not loaded")

    _library(monkeypatch, "easyocr", Reader=Exploding)

    with pytest.raises(DocumentParseError, match="RuntimeError"):
        EasyOcrEngine().recognise((_page(),))


def test_paddleocr_turns_detections_into_the_chunk_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _library(monkeypatch, "paddleocr", PaddleOCR=_Pipeline)

    document = PaddleOcrEngine().recognise((_page(),), language="ar")

    page = document.pages[0]
    assert document.engine == PADDLEOCR_ENGINE
    assert [block.text for block in page.blocks] == ["Cell Structure", "notes"]
    # **All three, including the blank one**, because this adapter collects the pipeline's
    # scores before it filters empty text. The two candidates therefore compute a page
    # confidence slightly differently, which is worth knowing and is not worth reconciling:
    # `ParsedPage.confidence` feeds §10.3.3's gate 1 in production and feeds none of the
    # bake-off's three measures, so it cannot move a comparison these engines took part in.
    assert page.confidence == pytest.approx((0.9 + 0.4 + 0.7) / 3)
    box = page.blocks[0].bbox
    assert box is not None
    assert (box.left, box.width, box.top, box.height) == pytest.approx((0.1, 0.8, 0.1, 0.2))


def test_paddleocr_scores_recognition_rather_than_layout_restoration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The three enrichment stages are off, and oneDNN with them.

    The first is so the harness compares recognition rather than a different pipeline; the
    second is a correctness fix — PaddlePaddle's oneDNN executor raises on the detection model
    on this build, which would score the engine zero everywhere and report a library defect as
    an engine verdict.
    """
    built: list[dict[str, object]] = []

    class Recording(_Pipeline):
        def __init__(self, **kwargs: object) -> None:
            built.append(kwargs)
            super().__init__(**kwargs)

    _library(monkeypatch, "paddleocr", PaddleOCR=Recording)

    PaddleOcrEngine().recognise((_page(),), language="ar")

    assert built[0]["lang"] == "ar"
    assert built[0]["enable_mkldnn"] is False
    assert not built[0]["use_doc_orientation_classify"]
    assert not built[0]["use_doc_unwarping"]
    assert not built[0]["use_textline_orientation"]


def test_paddleocr_falls_back_to_detection_polygons(monkeypatch: pytest.MonkeyPatch) -> None:
    """`rec_polys` where the pipeline reports them, `dt_polys` where it does not."""

    class Detections(_Pipeline):
        def predict(self, array: object) -> list[dict[str, object]]:
            return [{"rec_texts": ["Cell Structure"], "rec_scores": [0.8], "dt_polys": [POLYGON]}]

    _library(monkeypatch, "paddleocr", PaddleOCR=Detections)

    block = PaddleOcrEngine().recognise((_page(),)).pages[0].blocks[0]

    assert block.page == 1
    assert block.bbox is not None


def test_paddleocr_text_without_a_polygon_carries_no_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§10.4's pairing rule: a block with no rectangle carries no page either."""

    class Textless(_Pipeline):
        def predict(self, array: object) -> list[dict[str, object]]:
            return [{"rec_texts": ["Cell Structure"], "rec_scores": [0.8]}]

    _library(monkeypatch, "paddleocr", PaddleOCR=Textless)

    block = PaddleOcrEngine().recognise((_page(),)).pages[0].blocks[0]

    assert block.page is None
    assert block.bbox is None


def test_paddleocr_failure_is_the_document_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    class Exploding(_Pipeline):
        def predict(self, array: object) -> list[dict[str, object]]:
            raise RuntimeError("the runtime is unavailable")

    _library(monkeypatch, "paddleocr", PaddleOCR=Exploding)

    with pytest.raises(DocumentParseError, match="RuntimeError"):
        PaddleOcrEngine().recognise((_page(),))


@pytest.mark.parametrize("library", ["easyocr", "paddleocr"])
def test_an_uninstalled_local_engine_is_unavailable_rather_than_broken(
    monkeypatch: pytest.MonkeyPatch, library: str
) -> None:
    """§32.44: the `bakeoff` group is absent from the ingestion image by design, so these
    report unavailable there rather than raising on first use."""

    class Blocker:
        def find_spec(self, name: str, path: object = None, target: object = None) -> None:
            if name.split(".")[0] == library:
                raise ImportError(f"No module named {name!r}")
            return None

    for name in list(sys.modules):
        if name.split(".")[0] == library:
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(sys, "meta_path", [Blocker(), *sys.meta_path])
    engine = EasyOcrEngine() if library == "easyocr" else PaddleOcrEngine()

    assert not engine.available()
