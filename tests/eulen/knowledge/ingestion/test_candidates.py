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
