"""Engine resolution: §10.3.4's "a configuration value and a dependency, not the pipeline".

**The whole claim of the engine-agnostic design is testable in one place**, and this is it. If
`INGESTION_OCR_ENGINE` is what the bake-off's outcome changes, then changing it has to change
what the deployment serves — and setting it to something nothing implements has to fail loudly
rather than quietly serving a different engine while every log line says the run was fine.

The accepted-type filtering is the other half: §7.6's first property is that the composer is
never offered a type the backend cannot process, and it is only true if the registry is
filtered by what the *engines* report rather than by what configuration claims (§32.44).
"""

from __future__ import annotations

import httpx2
import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.knowledge.ingestion import decoders
from eulen.knowledge.ingestion import registry as registry_module
from eulen.knowledge.ingestion.apart import Apart, DoclingProcess
from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
from eulen.knowledge.ingestion.candidates import (
    EASYOCR_ENGINE,
    PADDLEOCR_ENGINE,
)
from eulen.knowledge.ingestion.ocr import RAPIDOCR_ENGINE, RapidOcrEngine
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.runtime import (
    HANDWRITING_CLEARED,
    OCR_ENGINES,
    HandwritingNotClearedError,
    UnknownOcrEngineError,
    build_ingestion_runtime,
    build_ocr_engine,
    build_parsers,
)
from tests.eulen.knowledge.ingestion.conftest import without_packages


@pytest.fixture
def settings() -> AppSettings:
    """The test profile with the handwriting claim withdrawn.

    `INGESTION_OCR_HANDWRITING_ACCEPTED` defaults true because the adopted engine cleared
    §10.3.4's bar, and `runtime.py` refuses that flag for an engine no run has cleared — so a
    fixture that inherited it could not build the four registered alternatives at all. Every
    case that is *about* the flag sets it back explicitly.
    """
    return load_settings(Environment.TEST).model_copy(
        update={"ingestion_ocr_handwriting_accepted": False}
    )


@pytest.fixture
def client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient()


# ---------------------------------------------------------------- engine selection ---


@pytest.mark.parametrize(
    "name",
    [
        AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
        RAPIDOCR_ENGINE,
        EASYOCR_ENGINE,
        PADDLEOCR_ENGINE,
    ],
)
def test_the_configured_engine_is_the_one_built(settings: AppSettings, name: str) -> None:
    """Every registered name, because the bake-off's outcome is adopted by setting one of
    them and a name that resolved to a different engine would make the winner unadoptable."""
    engine = build_ocr_engine(settings.model_copy(update={"ingestion_ocr_engine": name}))

    assert engine is not None
    assert engine.name == name


def test_every_registered_name_resolves(settings: AppSettings) -> None:
    """The set and the builder cannot drift apart.

    `OCR_ENGINES` is what `--engine` offers and what startup validates against, so a name in
    it that the builder did not handle would pass validation and then serve the fallback —
    the exact silent substitution `test_an_unimplemented_engine_fails_at_startup` exists to
    prevent, arriving through the other door.
    """
    resolved = {
        build_ocr_engine(settings.model_copy(update={"ingestion_ocr_engine": name})).name  # type: ignore[union-attr]
        for name in OCR_ENGINES
    }

    assert resolved == OCR_ENGINES


def test_no_configured_engine_means_no_engine(settings: AppSettings) -> None:
    """§32.44: an unset value is a route this deployment does not serve, not a default."""
    assert build_ocr_engine(settings.model_copy(update={"ingestion_ocr_engine": None})) is None
    assert build_ocr_engine(settings.model_copy(update={"ingestion_ocr_engine": "  "})) is None


def test_an_unimplemented_engine_fails_at_startup(settings: AppSettings) -> None:
    """A deployment that named an engine has stated an intention.

    Quietly serving a different one — or none — would make the bake-off's recorded winner and
    the running system disagree while every log line said the run was fine.
    """
    with pytest.raises(UnknownOcrEngineError, match="qari-ocr"):
        build_ocr_engine(settings.model_copy(update={"ingestion_ocr_engine": "qari-ocr"}))


def test_the_error_names_what_is_implemented(settings: AppSettings) -> None:
    """A startup failure that does not say what would have worked is a failure somebody has to
    read source to resolve."""
    with pytest.raises(UnknownOcrEngineError) as failure:
        build_ocr_engine(settings.model_copy(update={"ingestion_ocr_engine": "nope"}))

    assert RAPIDOCR_ENGINE in str(failure.value)


def test_the_handwriting_flag_reaches_the_engine(settings: AppSettings) -> None:
    """What §10.3.4's acceptance gate sets, and the only way the capability becomes true."""
    engine = build_ocr_engine(
        settings.model_copy(update={"ingestion_ocr_handwriting_accepted": True})
    )

    assert engine is not None
    assert engine.handles_handwriting()


def test_the_shipped_default_is_the_engine_the_gate_cleared() -> None:
    """The two values `eval/ocr/README.md` records a run deciding, read off the real profile.

    Together they are the whole cost of §10.3.4's outcome — "a configuration value and a
    dependency, not the pipeline" — so a default that drifted from the published report would
    make the running system and the evidence for it disagree silently.
    """
    shipped = load_settings(Environment.TEST)

    assert shipped.ingestion_ocr_engine == AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert shipped.ingestion_ocr_handwriting_accepted
    assert AZURE_DOCUMENT_INTELLIGENCE_ENGINE in HANDWRITING_CLEARED


def test_claiming_handwriting_for_an_uncleared_engine_fails_at_startup(
    settings: AppSettings,
) -> None:
    """§7.6: the product never claims a capability nobody measured.

    The acceptance flag is global and the capability is not, so an operator who falls back to
    a local engine — a host that cannot reach the service, an image without the dependency —
    and leaves the flag where it was would have Eulen claiming handwriting on an engine that
    measured 0.386 on Arabic. Refused for the same reason an unknown engine name is: the
    deployment stated an intention this build cannot honour.
    """
    with pytest.raises(HandwritingNotClearedError, match=PADDLEOCR_ENGINE):
        build_ocr_engine(
            settings.model_copy(
                update={
                    "ingestion_ocr_engine": PADDLEOCR_ENGINE,
                    "ingestion_ocr_handwriting_accepted": True,
                }
            )
        )


def test_an_uncleared_engine_is_still_selectable_without_the_claim(
    settings: AppSettings,
) -> None:
    """What is refused is the claim, never the engine.

    §33.1 item 1's gate is a standing measurement rather than a one-time decision, so every
    scored engine stays buildable — the fallback is a real deployment, it simply does not read
    handwriting.
    """
    engine = build_ocr_engine(
        settings.model_copy(update={"ingestion_ocr_engine": PADDLEOCR_ENGINE})
    )

    assert engine is not None
    assert not engine.handles_handwriting()


def test_the_implemented_set_is_not_empty() -> None:
    """A build that implemented no engine would serve no image route at all, and would say so
    only by the registry going quiet."""
    assert OCR_ENGINES


# ------------------------------------------------------------------ route resolution ---


def test_the_image_route_exists_only_with_an_ocr_engine(settings: AppSettings) -> None:
    """An absent key is a type the composer never offers; a present one that fails is a
    rejection state §7.6 says should not exist."""
    with_ocr = build_parsers(settings, build_ocr_engine(settings))
    without_ocr = build_parsers(settings, None)

    assert IngestionRoute.IMAGE in with_ocr
    assert IngestionRoute.IMAGE not in without_ocr


def test_the_paged_route_survives_without_an_ocr_engine(settings: AppSettings) -> None:
    """A corpus of born-digital PDFs is a real and usable deployment.

    Withdrawing PDF entirely because no OCR engine is configured would be a larger claim than
    the truth — the branch falls back per page, and `Pipeline` refuses only the scans.
    """
    assert IngestionRoute.PAGED in build_parsers(settings, None)


def test_what_unpacks_a_file_reads_it_in_a_process_of_its_own(settings: AppSettings) -> None:
    """A file that ends its reader ends no worker, and slides do not wait behind a long PDF."""
    parsers = build_parsers(settings, None)
    routes = (IngestionRoute.PAGED, IngestionRoute.STRUCTURAL, IngestionRoute.SPREADSHEET)
    apart = [parsers[route] for route in routes]

    assert isinstance(apart[0], DoclingProcess)
    assert all(isinstance(parser, Apart) for parser in apart)
    assert [parser.name for parser in apart] == ["docling", "docling", "spreadsheet"]
    assert apart[1] is not apart[0]


def test_the_audio_route_needs_a_transcription_model(settings: AppSettings) -> None:
    """§32.44 again: an unset `TRANSCRIPTION_MODEL` removes audio from what is offered rather
    than producing an upload that fails after a student has waited for a 200 MB transfer."""
    unset = build_parsers(settings.model_copy(update={"transcription_model": None}), None)
    configured = build_parsers(
        settings.model_copy(
            update={
                "transcription_model": "openai/whisper-large-v3-turbo",
                "model_gateway_base_url": "https://openrouter.ai/api/v1",
            }
        ),
        None,
    )

    assert IngestionRoute.AUDIO not in unset
    assert IngestionRoute.AUDIO in configured


def test_a_transcription_model_without_an_endpoint_is_not_available(
    settings: AppSettings,
) -> None:
    """Both, because either alone is a half-configuration that would fail on first use."""
    parsers = build_parsers(
        settings.model_copy(
            update={
                "transcription_model": "openai/whisper-large-v3-turbo",
                "model_gateway_base_url": None,
            }
        ),
        None,
    )

    assert IngestionRoute.AUDIO not in parsers


# ------------------------------------------------------ what the registry then offers ---


def test_accepted_types_follow_the_engines_rather_than_the_registry(
    settings: AppSettings, client: httpx2.AsyncClient
) -> None:
    """§7.6's first property, end to end.

    With no OCR engine and no transcription model, images and audio disappear from what is
    published — so no composer offers them and no student meets the refusal.
    """
    runtime = build_ingestion_runtime(
        settings.model_copy(update={"ingestion_ocr_engine": None, "transcription_model": None}),
        client,
    )

    offered = {entry.mime for entry in runtime.accepted_types()}

    assert "image/png" not in offered
    assert "audio/mpeg" not in offered
    assert "application/pdf" in offered
    assert "text/plain" in offered


# What the engine has to be able to do before this test can mean anything. Same shape as
# `test_ocr.py`'s `real_engine`, and for the same reason: `onnxruntime` is declared in
# `bakeoff`, not `ingest`, so a shell that has not installed that group has the wrapper
# (`rapidocr`, which `docling` pulls in) and no backend under it. `test_ocr.py` skips its
# real-engine cases there rather than failing on an assertion that names no cause, and this
# is that same case one level up: it composes accepted types from an engine that has to
# actually serve. `test_ocr.py::test_no_inference_backend_means_no_engine` is what proves
# the unavailable answer; this proves what a *serving* engine publishes.
real_engine = pytest.mark.skipif(
    not RapidOcrEngine().available(),
    reason="the bakeoff group is not installed; rapidocr has no inference backend here",
)


@real_engine
def test_images_are_offered_when_an_engine_serves_them(
    settings: AppSettings, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # HEIC is offered only where its decoder is installed (`test_registry.py` holds both
    # halves of that); what is proved here is the engine, so the decoder is present.
    monkeypatch.setattr(registry_module, "find_spec", lambda name: object())
    monkeypatch.setattr(decoders, "passes", lambda name: True)
    runtime = build_ingestion_runtime(
        settings.model_copy(update={"ingestion_ocr_engine": RAPIDOCR_ENGINE}), client
    )

    offered = {entry.mime for entry in runtime.accepted_types()}

    assert {"image/png", "image/jpeg", "image/webp", "image/heic"} <= offered


def test_the_ingestion_image_needs_no_local_ocr_engine(
    settings: AppSettings, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What moving four engines out of the `ingest` group actually claims, proved rather than
    asserted in a comment.

    §10.3.4's gate selected a hosted service, so `pyproject.toml`'s ingestion group no longer
    carries `paddleocr`, `paddlepaddle`, `rapidocr` or `onnxruntime` — roughly a gigabyte of
    ML runtime. That is only true if nothing on the import path reaches for them, which a
    module-level import in any adapter would quietly break. The blocker below is the image:
    every local engine is unimportable, and the adopted one still resolves and still offers
    images.
    """

    without_packages(
        monkeypatch,
        frozenset({"rapidocr", "easyocr", "paddleocr", "paddlepaddle", "paddlex", "onnxruntime"}),
    )
    monkeypatch.setattr(registry_module, "find_spec", lambda name: object())
    monkeypatch.setattr(decoders, "passes", lambda name: True)
    hosted = settings.model_copy(
        update={
            "ingestion_ocr_engine": AZURE_DOCUMENT_INTELLIGENCE_ENGINE,
            "ingestion_ocr_endpoint": "https://eulen.test.cognitiveservices.azure.com/",
            "ingestion_ocr_api_key": "k" * 40,
        }
    )

    runtime = build_ingestion_runtime(hosted, client)

    offered = {entry.mime for entry in runtime.accepted_types()}
    assert {"image/png", "image/jpeg", "image/webp", "image/heic"} <= offered


def test_the_api_image_must_install_the_group_it_publishes_from(
    settings: AppSettings, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§32.44 makes availability an import probe, so the probe has to run where the answer is.

    `GET /v1/capabilities/attachments` is served by `api`, and `POST /v1/attachments`
    validates against the same answer. An `api` image built without the document-processing
    group publishes **only text, citation and spreadsheet files** — no PDF, no Word or
    PowerPoint, no audio, and no images with this OCR engine — whatever the workers are able to
    process, because every other route probes for a library that image never installed.

    This is why the `Procfile` puts `api` on the `--group ingest` line. Asserting it here
    rather than trusting the recipe: the failure is silent, and its symptom is a composer that
    offers a student nothing to upload.
    """

    without_packages(
        monkeypatch,
        frozenset(
            {
                "docling",
                "docling_core",
                "docling_ibm_models",
                "docling_parse",
                "pdfplumber",
                "azure",
            }
        ),
    )
    configured = settings.model_copy(
        update={
            "ingestion_ocr_endpoint": "https://eulen.test.cognitiveservices.azure.com/",
            "ingestion_ocr_api_key": "k" * 40,
        }
    )

    runtime = build_ingestion_runtime(configured, client)

    offered = {entry.mime for entry in runtime.accepted_types()}
    assert "text/plain" in offered
    assert "application/pdf" not in offered
    assert "image/png" not in offered


def test_an_unconfigured_service_withdraws_images_and_keeps_everything_else(
    settings: AppSettings, client: httpx2.AsyncClient
) -> None:
    """§32.44, and the reason no Azure value is a deployment blocker.

    An endpoint and a key that have not been provisioned yet produce a deployment that
    publishes no image route — the composer stops offering one — rather than a student
    discovering the gap after an upload. PDFs and text are unaffected: the born-digital branch
    needs no OCR engine.
    """
    runtime = build_ingestion_runtime(settings, client)

    offered = {entry.mime for entry in runtime.accepted_types()}

    assert "image/png" not in offered
    assert {"application/pdf", "text/plain"} <= offered


def test_the_runtime_carries_the_manifest_key_and_the_reference_client(
    settings: AppSettings, client: httpx2.AsyncClient
) -> None:
    runtime = build_ingestion_runtime(settings, client)

    assert runtime.manifest_key == settings.ingestion_manifest_key
    assert not runtime.grobid.available()
