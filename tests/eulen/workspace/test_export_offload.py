"""Long synchronous work runs off the event loop.

Pure: it exercises `jobs._offload`, the thread hop every synchronous renderer in the export
job takes so the loop keeps servicing `worker.claimed`'s claim renewal (§24.3), the reader of
an uploaded reference file, which takes it too, and the search for a selection in a student's file,
which would otherwise hold up every request the API is serving.
"""

from __future__ import annotations

import threading
import uuid
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest

from eulen.chat.attachment_context import reassemble
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace import library
from eulen.workspace.reference_manager import file_import


async def test_a_synchronous_renderer_runs_on_another_thread() -> None:
    loop_thread = threading.get_ident()

    worker_thread = await workspace_jobs._offload(threading.get_ident)

    assert worker_thread != loop_thread


async def test_a_reference_file_is_read_on_another_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    read_on: list[int] = []

    def parse(_filename: str, _data: bytes) -> NoReturn:
        read_on.append(threading.get_ident())
        raise file_import.UnrecognisedReferenceFileError

    class Held:
        async def exists(self, _key: str) -> bool:
            return True

        async def get(self, _key: str) -> bytes:
            return b"TY  - JOUR"

        async def delete(self, _key: str) -> None:
            return None

    async def may_import(_jobs: workspace_jobs.WorkspaceJobs, _owner: uuid.UUID) -> bool:
        return True

    monkeypatch.setattr(workspace_jobs, "_may_import", may_import)
    monkeypatch.setattr(file_import, "parse", parse)
    jobs = workspace_jobs.WorkspaceJobs(
        database=cast(Any, None),
        storage=cast(Any, Held()),
        ingestor=None,
        queue_name="queue",
        http=cast(Any, None),
        english_configuration="english",
        arabic_configuration="arabic",
        reference_manager_import_max_entries=10,
    )

    ended = await workspace_jobs.import_reference_file(
        {workspace_jobs.STATE_KEY: jobs}, str(uuid.uuid4()), "library.ris", "tmp/file"
    )

    assert ended == "unrecognised_file"
    assert read_on and threading.get_ident() not in read_on


async def test_a_selection_is_looked_for_on_another_thread_and_reads_each_chunk_a_few_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file without pages is one long text, and putting it together again for every chunk of it
    took seconds."""
    chunks = [
        SimpleNamespace(
            id=uuid.uuid4(),
            # Each repeats the end of the one before it, but for every tenth.
            text=f"{'ends here.\n' if index % 10 else ''}Sentence {index} ends here.",
            carried_characters=len("ends here.") if index % 10 else 0,
            page=None,
        )
        for index in range(200)
    ]
    read_on: list[int] = []
    read = 0

    def counted(pieces: list[tuple[str, int]]) -> str:
        nonlocal read
        read_on.append(threading.get_ident())
        read += sum(len(text) for text, _ in pieces)
        return reassemble(pieces)

    class Reading:
        async def execute(self, _statement: object) -> Reading:
            return self

        def all(self) -> list[SimpleNamespace]:
            return chunks

    monkeypatch.setattr(library, "reassemble", counted)
    looked_for = (0, 9, 10, 137, 199)

    for index in looked_for:
        said = f"Sentence {index} ends"
        found = await library.find_in_file(cast(Any, Reading()), uuid.uuid4(), 1, said)
        assert found == library.Found(text=said, chunk_id=chunks[index].id)

    assert threading.get_ident() not in read_on
    assert read < len(looked_for) * 4 * sum(len(chunk.text) for chunk in chunks)
