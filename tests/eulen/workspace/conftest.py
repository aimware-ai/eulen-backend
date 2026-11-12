"""The workspace routes and jobs, over the real application (§16).

Swapped are the two collaborators a route test must control: the broker, recorded (a double
for ARQ's pool, never for the route — `tests/eulen/agent/conftest.py`'s `RecordingQueue`),
and object storage, pointed at the real private bucket where a test needs one (§29.3). The
jobs are called with the exact collaborators `eulen/worker.py` assembles for them.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import httpx
import httpx2
import pytest
from fastapi import FastAPI

from config import Environment, load_settings
from eulen.data.objects import ObjectStorage
from eulen.inference.client import CredentialReference, InferenceClient
from eulen.inference.metered import MeteredInference
from eulen.inference.structured import StructuredOutput
from eulen.worker import MAX_TRIES
from eulen.workspace.jobs import STATE_KEY, WorkspaceJobs
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from tests.eulen.agent.conftest import Provider, RecordingQueue
from tests.eulen.inference.conftest import API_KEY, CONTEXT_WINDOW, LEVELS, MODEL, OUTPUT_CAPS


def workspace_of(app: FastAPI) -> WorkspaceRuntime:
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, WorkspaceRuntime)
    return runtime


@pytest.fixture
def queue() -> RecordingQueue:
    return RecordingQueue()


@pytest.fixture
def provider() -> Provider:
    return Provider()


def install_provider(app: FastAPI, provider: Provider) -> WorkspaceRuntime:
    """Point the workspace's metered path at `provider`.

    The workspace shares the process's one `MeteredInference` (§16.1), so a test that has the
    assistant answer something has to rebuild that object around a client whose transport is
    the recorded provider — the same swap, and for the same reason, as the agent suite's
    `install`. Everything else about the metered path is the instance the lifespan built: the
    real admission controller, the real credit service, the real database.
    """
    workspace = workspace_of(app)
    client = InferenceClient(
        base_url="https://inference.test/v1",
        model=MODEL,
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: API_KEY),
        timeout_seconds=10.0,
        max_retries=0,
        attachment_byte_budget=65_536,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        levels=LEVELS,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider.respond)),
    )
    swapped = replace(
        workspace,
        metered=MeteredInference(
            database=workspace.database,
            metering=workspace.metered.credits,
            admission=workspace.metered.admission,
            client=client,
            structured=StructuredOutput(client),
        ),
    )
    setattr(app.state, STATE_ATTRIBUTE, swapped)
    return swapped


@pytest.fixture
def answering(api_app: FastAPI, workspace: WorkspaceRuntime, provider: Provider) -> Provider:
    """The workspace, with §16.2's drafting and §16.3's generation answering as `provider`."""
    install_provider(api_app, provider)
    return provider


@pytest.fixture
def workspace(api_app: FastAPI, queue: RecordingQueue) -> Iterator[WorkspaceRuntime]:
    """The workspace runtime, dispatching onto `queue`, with the `test` profile's storage."""
    swapped = replace(workspace_of(api_app), queue=queue)  # type: ignore[arg-type]
    setattr(api_app.state, STATE_ATTRIBUTE, swapped)
    yield swapped


@pytest.fixture
def bucket(object_storage_environment: dict[str, str]) -> ObjectStorage:
    """The real private bucket (§29.3)."""
    return ObjectStorage(
        load_settings(Environment.TEST).model_copy(
            update={key.lower(): value for key, value in object_storage_environment.items()}
        )
    )


@pytest.fixture
def stored(
    api_app: FastAPI, workspace: WorkspaceRuntime, bucket: ObjectStorage
) -> WorkspaceRuntime:
    """The workspace runtime, with the real bucket in place of the unconfigured one."""
    swapped = replace(workspace, storage=bucket)
    setattr(api_app.state, STATE_ATTRIBUTE, swapped)
    return swapped


def jobs_for(app: FastAPI, runtime: WorkspaceRuntime) -> WorkspaceJobs:
    """What `eulen/worker.py` parks under `STATE_KEY`, built from the running application."""
    return WorkspaceJobs(
        database=runtime.database,
        storage=runtime.storage,
        queue_name="eulen:jobs:long_running",
        ingestor=replace(runtime.ingestor, storage=runtime.storage),
        # The vendor imports are exercised against recorded fixtures in `reference_manager/`;
        # nothing here reaches a vendor, so an unconfigured client is the honest collaborator.
        http=httpx2.AsyncClient(),
        english_configuration=runtime.ingestor.english_configuration,
        arabic_configuration=runtime.ingestor.arabic_configuration,
        reference_manager_import_max_entries=runtime.reference_manager_import_max_entries,
        # The same box the process holds (§21.6). A job given no box cannot read a connection
        # the request path wrote, so the worker's own field is copied here rather than left at
        # its default — that is what the real worker does (`eulen/worker.py`).
        secrets=runtime.secrets,
        indexer=runtime.indexer,
        max_tries=MAX_TRIES,
        diagram_max_characters=runtime.diagram_max_characters,
    )


class RecordingArq:
    """The ARQ pool a job schedules its own next look through."""

    def __init__(self) -> None:
        self.enqueued: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def enqueue_job(self, *args: object, **kwargs: object) -> None:
        self.enqueued.append((args, kwargs))


def ctx(jobs: WorkspaceJobs, *, attempt: int = 1) -> dict[str, object]:
    """Exactly what the worker hands a job: its collaborators, which try this is, and the pool
    it can schedule itself again through."""
    return {STATE_KEY: jobs, "job_try": attempt, "redis": RecordingArq()}


ARABIC_FACE = "Noto Naskh Arabic"
"""The face `pdf_export.py`'s stylesheet names for Arabic — `diagrams.py`'s chart SVG and the
diagram browser's Mermaid configuration name it too, so it is the one face that has to be
installed for any of Eulen's Arabic output to be drawn rather than boxed."""


def _font_directories() -> list[Path]:
    """The directories fontconfig searches, which is what decides whether Pango finds a family.

    The system and per-user directories on Linux, and the two Windows keeps fonts in — read as
    paths rather than branched on by platform, because a directory that is not there simply
    yields no fonts.
    """
    home = Path.home()
    return [
        directory
        for directory in (
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            home / ".fonts",
            home / ".local/share/fonts",
            Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
            Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
            / "Microsoft/Windows/Fonts",
        )
        if directory.is_dir()
    ]


def installed_font_families() -> set[str]:
    """Every family name the installed font files advertise.

    Read out of the files with `fontTools` rather than by running `fc-list`, which is the tool
    that answers this on Linux and is exactly what is absent on the machine where the answer
    matters most — a developer's Windows box, where the PDF tests are meant to skip rather than
    fail. A collection (`.ttc`) is read as the several fonts it holds; a file that cannot be
    read at all is not this probe's subject and contributes no names.
    """
    from fontTools.ttLib import TTCollection, TTFont

    families: set[str] = set()
    for directory in _font_directories():
        for file in directory.rglob("*"):
            collection = file.suffix.lower() in {".ttc", ".otc"}
            if not collection and file.suffix.lower() not in {".ttf", ".otf"}:
                continue
            try:
                fonts = TTCollection(file).fonts if collection else [TTFont(file, lazy=True)]
                for font in fonts:
                    # Name id 1 is the family, 16 the typographic one a variable font uses.
                    for identifier in (1, 16):
                        family = font["name"].getDebugName(identifier)
                        if family:
                            families.add(family)
            except Exception:  # A damaged or exotic file is not a missing Arabic face.
                continue
    return families


def require_arabic_font() -> None:
    """Skip locally where no font carries Arabic — and **fail in CI**, which installs one.

    `pdf_export.py`'s stylesheet asks for `"Noto Sans", "Noto Naskh Arabic", sans-serif`, and
    the two PDF tests that read the embedded `/BaseFont` names are asserting the second half of
    that: Arabic reaching the file through a face that has its glyphs. Without such a face Pango
    still lays the text out — so the letters survive in the text layer and every other assertion
    in that module passes — and the file embeds a Latin face, which is a document a student
    cannot read. That failure used to arrive as a bare assertion about font names on a machine
    that had nothing wrong with it, and it is the same two tests the vellum evaluation recorded.
    This is `require_module`'s contract applied to a system asset: a skip that says what to
    install, and a defect in the build that gates a merge, where `fonts-noto-core` must be there.
    """
    if ARABIC_FACE in installed_font_families():
        return
    if os.environ.get("CI"):
        pytest.fail(
            f"No installed font is named {ARABIC_FACE!r} in CI. The test job installs "
            "`fonts-noto-core` alongside WeasyPrint's system libraries (`OPERATIONS.md` §1) — "
            "without it §29.2's Arabic PDF tests would pass while proving nothing about the "
            "face the exported document is set in."
        )
    pytest.skip(
        f"No installed font is named {ARABIC_FACE!r}, so an exported PDF would embed a Latin "
        "face and Arabic would reach the student as missing-glyph boxes. Install one — "
        "`apt-get install fonts-noto-core` on Debian and Ubuntu, which also supplies the "
        "`Noto Sans` the same stylesheet asks for."
    )
