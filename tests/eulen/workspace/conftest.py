"""The workspace routes and jobs, over the real application (§16).

Swapped are the two collaborators a route test must control: the broker, recorded (a double
for ARQ's pool, never for the route — `tests/eulen/agent/conftest.py`'s `RecordingQueue`),
and object storage, pointed at the real private bucket where a test needs one (§29.3). The
jobs are called with the exact collaborators `eulen/worker.py` assembles for them.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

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
from tests.eulen.inference.conftest import API_KEY, MODEL, OUTPUT_CAPS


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
def answering(
    api_app: FastAPI, workspace: WorkspaceRuntime, provider: Provider
) -> Provider:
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
        refresh_margin_seconds=runtime.reference_manager_refresh_margin_seconds,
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
