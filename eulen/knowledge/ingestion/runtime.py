"""Assembling the ingestion layer once per process (§10.3.4, §32.28, §32.44).

**This module is the configuration §10.3.4 requires the engine choice to be.** Which engine
serves which route is decided here and nowhere else, so the Arabic acceptance bake-off's
outcome is a settings value plus a registration — `pipeline.py` names routes, `registry.py`
names types, and neither names a library.

**Two pipelines, one assembly** (§32.28). The interactive attachment path and the batch
book-library path get the *same* `Pipeline`, because what §32.28 separates is their latency,
their budget and what they write — not whether a PDF is sanitised or whether the quality gates
run. What differs is built above this: `chat/ingestion.py` and `workspace/ingestion.py` run
inside a metered student action on the long-running queue, and `batch.py` runs unmetered from
the run-and-release `ingest` image.

**Configuration is not availability** (§32.44). An `api` image with no document-processing
group installed produces a runtime whose structural parser reports unavailable — so
`GET /v1/capabilities/attachments` publishes only the routes that image can serve, and an
upload of a type it cannot process is refused before it is stored rather than after a student
has waited for it. An unset `TRANSCRIPTION_MODEL` removes audio the same way. Neither is a
broken deployment; both are honest ones.

**An unknown engine name is a startup failure, not a silent fallback.** A deployment that set
`INGESTION_OCR_ENGINE` to a value nothing implements has stated an intention, and quietly
serving a different engine — or none — would make the bake-off's recorded winner and the
running system disagree while every log line said the run was fine. The same rule covers the
handwriting flag: an engine no run has cleared cannot be configured as one that has.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

import httpx2

from config.base import AppSettings
from eulen.accounts.pricing.vendors import Vendor
from eulen.inference.client import CredentialReference
from eulen.inference.runtime import GATEWAY_CREDENTIAL_ENTRY_POINT
from eulen.knowledge.ingestion.apart import Apart, DoclingProcess
from eulen.knowledge.ingestion.azure_ocr import (
    AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
    AzureDocumentIntelligenceEngine,
)
from eulen.knowledge.ingestion.candidates import (
    EASYOCR_ENGINE,
    PADDLEOCR_ENGINE,
    EasyOcrEngine,
    PaddleOcrEngine,
)
from eulen.knowledge.ingestion.deepseek_ocr import (
    DEEPSEEK_OCR_ENGINE,
    OCR_PATH,
    DeepSeekOcrEngine,
)
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.ocr import RAPIDOCR_ENGINE, OcrParser, RapidOcrEngine
from eulen.knowledge.ingestion.parsers import DocumentParser, OcrEngine
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.plain import (
    CitationParser,
    NotebookParser,
    SpreadsheetParser,
    TextParser,
)
from eulen.knowledge.ingestion.registry import ACCEPTED_TYPES, AcceptedType, IngestionRoute
from eulen.knowledge.ingestion.structural import DoclingParser
from eulen.knowledge.ingestion.transcribe import TranscriptionEngine

logger = logging.getLogger(__name__)

STATE_ATTRIBUTE: Final = "ingestion"
"""Where the runtime lives on `app.state`."""

OCR_ENGINES: Final[frozenset[str]] = frozenset(
    {
        AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
        DEEPSEEK_OCR_ENGINE,
        RAPIDOCR_ENGINE,
        EASYOCR_ENGINE,
        PADDLEOCR_ENGINE,
    }
)
"""Every OCR engine name this build implements (§10.3.4).

Five, and the set is what makes a name selectable: `INGESTION_OCR_ENGINE` is refused at
startup for anything absent from it, so a deployment cannot silently run an engine nobody
scored. One is the adopted production engine, one is hosted at the chat route's origin and
three run locally; adding a sixth is an adapter plus an entry here.

**Registered is not running** (§32.44). `azure-document-intelligence` is what
`eval/ocr/README.md` records the acceptance gate selecting; the other four remain here
because §33.1 item 1's gate is a standing measurement rather than a one-time decision, and an
engine that cannot be built cannot be re-scored against the winner when the Jordanian
handwriting corpus arrives.
"""

BILLED_OCR_ENGINES: Final[Mapping[str, Vendor]] = MappingProxyType(
    {
        AZURE_DOCUMENT_INTELLIGENCE_ENGINE: Vendor.AZURE_DOCUMENT_INTELLIGENCE,
        DEEPSEEK_OCR_ENGINE: Vendor.DEEPSEEK_OCR,
    }
)
"""The OCR engines that bill per page, and the vendor each one bills as (§18.9 Group C).

**Two of the five, and that asymmetry is the whole reason this mapping exists.** The other
three run on hardware the ingestion image already pays for, so their marginal cost is
CPU-seconds rather than an invoice — `eval/ocr/README.md` prices them at a measured zero and
says so. Azure Document Intelligence and DeepSeek's OCR API are hosted services billed per
page, the line §18.9 Group C calls the largest on the platform-cost register.

**Engine names and vendor wire values are separate identities on purpose.** An engine is an
adapter this build implements; a vendor is somebody who sends an invoice. They differ even
for the one pairing here — `azure-document-intelligence` against `azure_document_intelligence`
— and a lookup that assumed they were the same string would break silently the first time an
engine was renamed or a second engine reached the same vendor.

Read-only, so a process cannot quietly decide a local engine bills.
"""

HANDWRITING_CLEARED: Final[frozenset[str]] = frozenset({AZURE_DOCUMENT_INTELLIGENCE_ENGINE})
"""The engines a recorded run has cleared for handwritten input (§7.6, §10.3.4).

One, and it took fourteen candidates to get there: the bar is the *worse* of Arabic and
English against a 0.75 floor, and every other engine ever scored failed it — the best bar any
of the other thirteen reached was 0.680.

**This exists because the acceptance flag is global and the capability is not.** An operator
who falls back to a local engine on a host that cannot reach the service, and leaves
`INGESTION_OCR_HANDWRITING_ACCEPTED` where it was, would have Eulen claiming a capability that
engine measured 0.386 on. §7.6's rule is that the product never claims a capability nobody
measured, so the combination is refused at startup for exactly the reason an unknown engine
name is.
"""


class UnknownOcrEngineError(ValueError):
    """`INGESTION_OCR_ENGINE` named an engine this build does not implement."""

    def __init__(self, name: str) -> None:
        self.name = name
        known = ", ".join(sorted(OCR_ENGINES))
        super().__init__(
            f"{name!r} is not an OCR engine this build implements. Implemented: {known}. "
            "Leave INGESTION_OCR_ENGINE unset to serve no OCR route at all."
        )


class HandwritingNotClearedError(ValueError):
    """`INGESTION_OCR_HANDWRITING_ACCEPTED` is true for an engine no run has cleared."""

    def __init__(self, name: str) -> None:
        self.name = name
        cleared = ", ".join(sorted(HANDWRITING_CLEARED))
        super().__init__(
            f"{name!r} has not cleared the handwriting bar in any recorded run, so "
            "INGESTION_OCR_HANDWRITING_ACCEPTED cannot be true for it (§7.6, §10.3.4). "
            f"Cleared: {cleared}. Set it false, or run tools/ocr_bakeoff.py and adopt what "
            "the report clears."
        )


@dataclass(frozen=True, slots=True)
class IngestionRuntime:
    """The per-process ingestion collaborators."""

    pipeline: Pipeline
    grobid: GrobidClient
    manifest_key: str

    def accepted_types(self) -> tuple[AcceptedType, ...]:
        """The registry rows this deployment can actually serve (§7.6's property 1).

        What `GET /v1/capabilities/attachments` publishes, and what `POST /v1/attachments`
        validates against — one answer, so a client cannot be offered a type the upload
        endpoint would then refuse.
        """
        return self.pipeline.accepted_types()

    def extension_states(self) -> dict[str, bool]:
        """Whether each document engine this process built can run (§3.3,
        `EULEN_MODULAR_MONOLITH.md` §5.3): the routes the pipeline serves, which are its parsers'
        own `available()`, and Grobid's. OCR is the image route, which exists only where an engine
        is configured and its SDK imports."""
        routes = self.pipeline.available_routes()
        return {
            "ocr": IngestionRoute.IMAGE in routes,
            "parser.structural": IngestionRoute.STRUCTURAL in routes,
            "parser.transcription": IngestionRoute.AUDIO in routes,
            "parser.grobid": self.grobid.available(),
        }


def build_ocr_engine(settings: AppSettings) -> OcrEngine | None:
    """The configured OCR engine, or `None` where none is (§10.3.4, §32.44).

    One `match` over the registered names and no fallback: an unknown name raises, and a
    known one whose dependency is absent reports unavailable through its own `available()`.
    Those are two different failures — a deployment that named an engine this build does not
    implement has stated an intention, while one that named an engine it did not install has
    an image problem — and collapsing them would make the second look like a typo.
    """
    name = (settings.ingestion_ocr_engine or "").strip().casefold()
    if not name:
        return None
    if name not in OCR_ENGINES:
        raise UnknownOcrEngineError(name)

    accepted = settings.ingestion_ocr_handwriting_accepted
    if accepted and name not in HANDWRITING_CLEARED:
        raise HandwritingNotClearedError(name)
    if name == AZURE_DOCUMENT_INTELLIGENCE_ENGINE:
        return AzureDocumentIntelligenceEngine(
            endpoint=settings.ingestion_ocr_endpoint,
            credential=CredentialReference(
                entry_point="INGESTION_OCR_API_KEY", read=lambda: settings.ingestion_ocr_api_key
            ),
            handwriting_accepted=accepted,
            concurrency=settings.ingestion_ocr_concurrency,
        )
    if name == DEEPSEEK_OCR_ENGINE:
        origin = httpx2.URL(settings.inference_base_url or "").copy_with(
            path="/", query=None, fragment=None
        )
        return DeepSeekOcrEngine(
            endpoint=str(origin.join(OCR_PATH)) if settings.inference_base_url else "",
            api_key=settings.inference_api_key,
            handwriting_accepted=accepted,
            concurrency=settings.ingestion_ocr_concurrency,
        )
    if name == EASYOCR_ENGINE:
        return EasyOcrEngine(handwriting_accepted=accepted)
    if name == PADDLEOCR_ENGINE:
        return PaddleOcrEngine(handwriting_accepted=accepted)
    return RapidOcrEngine(handwriting_accepted=accepted)


def build_parsers(
    settings: AppSettings, ocr: OcrEngine | None
) -> dict[IngestionRoute, DocumentParser]:
    """§7.7's route table, bound to the engines this deployment has.

    A route with no parser is a route with no entry, which is what `for_routes` filters the
    accepted-type registry by. That is why `IMAGE` is absent rather than present-and-broken
    when no OCR engine is configured: an absent key is a type the composer never offers, and a
    present one that fails is a rejection state §7.6 says should not exist.

    What unpacks a file reads it in a process of its own (`apart.py`), and Word files and slides,
    which need none of Docling's models, do not wait behind the PDFs that do.
    """
    parsers: dict[IngestionRoute, DocumentParser] = {
        # `PAGED` needs the structural parser for a born-digital page; OCR is what the branch
        # falls back to per page, and `Pipeline` refuses a scan when it is absent. So the route is
        # offered on the structural parser alone: a corpus of born-digital PDFs is a real and
        # usable deployment, and withdrawing PDF entirely because no OCR engine is configured
        # would be a larger claim than the truth.
        IngestionRoute.PAGED: DoclingProcess(),
        IngestionRoute.STRUCTURAL: Apart(DoclingParser()),
        IngestionRoute.SPREADSHEET: Apart(SpreadsheetParser()),
        IngestionRoute.TEXT: TextParser(),
        IngestionRoute.NOTEBOOK: NotebookParser(),
        IngestionRoute.CITATION: CitationParser(),
    }

    if ocr is not None:
        parsers[IngestionRoute.IMAGE] = OcrParser(ocr)

    transcription = TranscriptionEngine(
        base_url=settings.model_gateway_base_url,
        model=settings.transcription_model,
        credential=CredentialReference(
            entry_point=GATEWAY_CREDENTIAL_ENTRY_POINT, read=lambda: settings.model_gateway_api_key
        ),
        timeout_seconds=settings.inference_request_timeout_seconds,
    )
    if transcription.available():
        parsers[IngestionRoute.AUDIO] = transcription
    return parsers


def build_ingestion_runtime(settings: AppSettings, client: httpx2.AsyncClient) -> IngestionRuntime:
    """Assemble §10.3's ingestion layer from the settings surface.

    `client` arrives from the caller rather than being built here: Grobid is reached over the
    process's one shared `httpx2` pool, exactly as every other outbound caller in this
    codebase is (§27).
    """
    ocr = build_ocr_engine(settings)
    pipeline = Pipeline(
        parsers=build_parsers(settings, ocr),
        ocr_engine=ocr,
        chunk_characters=settings.ingestion_chunk_characters,
        chunk_overlap=settings.ingestion_chunk_overlap_characters,
    )
    offered = {entry.mime for entry in pipeline.accepted_types()}
    logger.info(
        "Ingestion routes resolved",
        extra={
            "ingestion_routes": sorted(route.value for route in pipeline.available_routes()),
            "ingestion_ocr_engine": ocr.name if ocr is not None else None,
            "ingestion_types_offered": sorted(offered),
            # Types whose route is served but which this process could not be seen decoding
            # (`decoders.py`): the line an operator reads to learn that an image is missing a
            # library, rather than a student learning it from a failed upload.
            "ingestion_types_withdrawn": sorted(
                entry.mime
                for entry in ACCEPTED_TYPES
                if entry.route in pipeline.available_routes() and entry.mime not in offered
            ),
        },
    )
    return IngestionRuntime(
        pipeline=pipeline,
        grobid=GrobidClient(
            settings.grobid_url, client, timeout_seconds=settings.fetch_timeout_seconds
        ),
        manifest_key=settings.ingestion_manifest_key,
    )


__all__ = [
    "HANDWRITING_CLEARED",
    "OCR_ENGINES",
    "STATE_ATTRIBUTE",
    "HandwritingNotClearedError",
    "IngestionRuntime",
    "UnknownOcrEngineError",
    "build_ingestion_runtime",
    "build_ocr_engine",
    "build_parsers",
]
