"""Every type the product offers is a type this build was seen reading (§7.6's first property,
§32.44).

**The rule this enforces: never advertise support without a reliable decoder in production.**
`decoders.py` keeps a *running* process honest — a row whose decoder fails its canary is not
offered. This module is the other half, and it runs where every dependency group is installed
(CI installs `--all-groups`): for **each row of the registry**, a real file of that type goes
through the real sniffer, the real parsers and the real pipeline, and comes out the other side as
the text it carried. A row added to the registry with no sample fails here; a row whose decoder
regressed fails here; and a requirement missing from CI fails the build rather than skipping the
test (`require_module`), which is the difference between a proof and a hope.

Two routes stop short of the provider, by construction: a recording's text is made by the
transcription provider, so what is proved for audio is what the product itself does with the
file — recognises its container and reads its length, which is what sizes the hold — and a
page image is read by the OCR engine, so what is proved is that the file decodes to the pixels
the engine is shown.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from config import Environment, load_settings
from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion import decoders
from eulen.knowledge.ingestion.parsers import (
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.registry import ACCEPTED_TYPES, AcceptedType, IngestionRoute
from eulen.knowledge.ingestion.runtime import build_parsers
from eulen.knowledge.ingestion.sniff import sniff
from tests.eulen.knowledge.ingestion.conftest import require_docling_models, require_module
from tests.eulen.knowledge.ingestion.samples import MARKER, sample_for


class SeenOcr:
    """An OCR engine that records the pixels it was shown and reads a fixed line from them."""

    name = "seen"

    def __init__(self) -> None:
        self.shown: list[PageImage] = []

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.shown.extend(images)
        return ParsedDocument(
            pages=tuple(
                ParsedPage(
                    number=image.number,
                    blocks=(
                        ParsedBlock(
                            text=f"{MARKER} read from a picture.",
                            page=image.number,
                            bbox=Rect(top=0.1, left=0.1, width=0.5, height=0.1),
                            confidence=0.9,
                        ),
                    ),
                    confidence=0.9,
                )
                for image in images
            ),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
        )


@pytest.fixture(scope="module")
def ocr() -> SeenOcr:
    return SeenOcr()


@pytest.fixture(scope="module")
def pipeline(ocr: SeenOcr) -> Pipeline:
    """The production parsers (`build_parsers`), with a stand-in only for the two vendors."""
    settings = load_settings(Environment.TEST)
    return Pipeline(parsers=build_parsers(settings, ocr), ocr_engine=ocr)


def _ids(entry: AcceptedType) -> str:
    return entry.mime


@pytest.mark.parametrize("entry", ACCEPTED_TYPES, ids=_ids)
def test_a_real_file_of_every_offered_type_is_read(
    entry: AcceptedType, pipeline: Pipeline, ocr: SeenOcr
) -> None:
    for module in entry.requires:
        require_module(module)
    if entry.route is IngestionRoute.PAGED:
        # The one row whose parse resolves model weights: Docling reads a born-digital page
        # through its PDF pipeline, where every other route's backend has no model to load.
        require_docling_models()
    data = sample_for(entry.mime)

    assert entry.decodable(), f"{entry.mime} is not decodable here, so it would not be offered"
    assert sniff(data, declared=entry.mime).entry.mime == entry.mime

    if entry.route is IngestionRoute.AUDIO:
        # The provider makes the text; the product's own part is the container and the length.
        bound = pipeline.billing_bound(data, declared_mime=entry.mime)
        assert bound.audio_seconds >= 1
        return

    ocr.shown.clear()
    extraction = pipeline.extract(data, declared_mime=entry.mime)

    if entry.route is IngestionRoute.IMAGE:
        [shown] = ocr.shown
        assert shown.content[:8] == b"\x89PNG\r\n\x1a\n"  # every image reaches the engine as PNG
        assert shown.width > 0 and shown.height > 0
        assert extraction.ocr_pages == (1,)
    assert extraction.chunks, f"{entry.mime} was read as nothing"
    assert any(MARKER in chunk.text for chunk in extraction.chunks), entry.mime


def test_a_notebooks_stored_outputs_never_reach_the_text() -> None:
    from tests.eulen.knowledge.ingestion.samples import sample_for as sample

    settings = load_settings(Environment.TEST)
    pipeline = Pipeline(parsers=build_parsers(settings, None))
    data = sample("application/x-ipynb+json")

    extraction = pipeline.extract(data, declared_mime="application/x-ipynb+json")

    assert "STORED-OUTPUT" not in " ".join(chunk.text for chunk in extraction.chunks)


def test_every_row_of_the_registry_has_a_sample() -> None:
    """A type added without a sample is a type nobody has watched being read."""
    missing = []
    for entry in ACCEPTED_TYPES:
        try:
            sample_for(entry.mime)
        except KeyError:
            missing.append(entry.mime)

    assert missing == []


def test_every_row_is_offered_where_everything_is_installed(ocr: SeenOcr) -> None:
    """The deployment the CI build models — every group installed, an OCR engine and a
    transcriber present — offers the whole registry. If a canary, a requirement or a route
    withdrew a row here it would be withdrawn in production for the same reason."""
    for module in {module for entry in ACCEPTED_TYPES for module in entry.requires}:
        require_module(module)
    decoders.reset()
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "transcription_model": "openai/whisper-large-v3-turbo",
            "model_gateway_base_url": "https://x.test/v1",
        }
    )
    pipeline = Pipeline(parsers=build_parsers(settings, ocr), ocr_engine=ocr)

    offered = {entry.mime for entry in pipeline.accepted_types()}

    assert offered == {entry.mime for entry in ACCEPTED_TYPES}
    assert all(decoders.passes(name) for name in decoders.CANARIES)
