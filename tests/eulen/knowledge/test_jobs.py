"""The corpus retention sweep's wiring, against real Postgres (§25.3, §4.3, §10.3).

**Two of the three things this job reconciles are rows**, and the predicates themselves are held
where they live (`test_lifecycle.py`, `test_checkpoint_database.py`). The third lives in the
bucket, and this module holds the *wiring*: the job's context carries the storage, the page
renders nothing names are gone by the time it returns, and a bucket that does not answer costs
the job a retry rather than the corpus its chunk retention.

A double for *storage*, because the sweep's decision is "does any row name this key" and the
bucket's own listing and multi-object delete are exercised against the real bucket in
`tests/eulen/data/test_objects.py`. The rows here are real — the point of the wiring is that the
two halves meet.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.data.objects import (
    ObjectStorage,
    StoragePrefix,
    StoredObject,
    content_addressed_key,
    sha256_digest,
)
from eulen.data.scheduling import DueWork
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.jobs import (
    CONTEXT_CORPUS_RETENTION,
    READ_STATED_DOIS,
    STATED_DOIS_DELAY,
    CorpusRetention,
    ensure_corpus_schedules,
    read_stated_dois,
    sweep_superseded_chunks,
)
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, imageless_pdf


class _Prefix:
    """An in-memory `page/` prefix: what the job's sweep lists, and what it deleted."""

    def __init__(self) -> None:
        self.objects: dict[str, datetime] = {}
        self.deleted: list[str] = []

    def keep(self, key: str, *, at: datetime) -> None:
        self.objects[key] = at

    async def list_objects(self, prefix: StoragePrefix) -> AsyncIterator[StoredObject]:
        for key, written_at in sorted(self.objects.items()):
            if key.startswith(prefix.value):
                yield StoredObject(key=key, written_at=written_at)

    async def delete_many(self, keys: Sequence[str]) -> int:
        removed = 0
        for key in keys:
            if self.objects.pop(key, None) is not None:
                removed += 1
                self.deleted.append(key)
        return removed

    def as_storage(self) -> ObjectStorage:
        return cast("ObjectStorage", self)


class _Unreachable(_Prefix):
    """A bucket that never answers — what a storage outage looks like to the job."""

    def list_objects(self, prefix: StoragePrefix) -> AsyncIterator[StoredObject]:
        return self

    def __aiter__(self) -> AsyncIterator[StoredObject]:
        return self

    async def __anext__(self) -> StoredObject:
        raise RuntimeError("the bucket did not answer")


def _retention(database: Database, storage: _Prefix) -> CorpusRetention:
    return CorpusRetention(
        database=database,
        storage=storage.as_storage(),
        interval=timedelta(hours=24),
        older_than_days=30,
        limit=1000,
    )


async def test_the_job_releases_page_renders_that_no_row_names(database: Database) -> None:
    """A page render is put before the row that names it exists, so a run killed between the two
    leaves an object with no owner — and this job is the only thing that ever reconciles it.

    The context carries a `page/` prefix holding one old, unnamed key; the job runs; the key is
    gone by the time it returns, and the job still answers with its own subject, the chunk count.
    """
    storage = _Prefix()
    storage.keep(f"{StoragePrefix.PAGE_IMAGE.value}{uuid.uuid4().hex}", at=_old_enough())

    removed = await sweep_superseded_chunks(
        {CONTEXT_CORPUS_RETENTION: _retention(database, storage)}
    )

    assert removed == 0  # nothing superseded; the sweep's own subject is unchanged
    assert len(storage.deleted) == 1
    assert storage.objects == {}


async def test_a_bucket_that_does_not_answer_fails_the_job_after_the_rows_were_swept(
    database: Database,
) -> None:
    """The object sweep runs **last**, and the ordering is the contract: a bucket outage costs
    the job a retry — which is visible, and repeated only until storage answers — and never the
    corpus its chunk retention.
    """
    await _superseded_chunk(database)

    with pytest.raises(RuntimeError, match="the bucket did not answer"):
        await sweep_superseded_chunks(
            {CONTEXT_CORPUS_RETENTION: _retention(database, _Unreachable())}
        )

    async with database.session() as session:
        assert (await session.execute(select(CorpusChunk))).scalars().all() == []


def _old_enough() -> datetime:
    return datetime.now(UTC) - timedelta(days=90)


async def _superseded_chunk(database: Database) -> None:
    """One chunk retired 90 days ago, so the job's own subject has something to sweep."""
    async with database.session() as session:
        await _retired(session)


async def _retired(session: AsyncSession) -> None:
    document = await corpus.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="A retired textbook",
        language="en",
        licence_cleared_at=datetime.now(UTC),
    )
    await corpus.add_chunk(
        session,
        document,
        body="Ribosomes translate messenger RNA into polypeptide chains during elongation.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    await lifecycle.supersede(session, document.id, now=_old_enough())


class _Files:
    """The stored files by their content address; `down` does not answer, and every other key is
    answered as an object that is gone."""

    def __init__(self, *files: bytes, down: str | None = None) -> None:
        self.files = {_address(sha256_digest(data)): data for data in files}
        self.down = down

    async def get(self, key: str) -> bytes:
        if key == self.down:
            raise ConnectionError("the bucket did not answer")
        if key not in self.files:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},  # type: ignore[typeddict-item]
                "GetObject",
            )
        return self.files[key]


def _address(digest: str) -> str:
    return content_addressed_key(StoragePrefix.ATTACHMENT, digest)


def _reading(database: Database, files: _Files) -> dict[str, object]:
    retention = CorpusRetention(
        database=database,
        storage=cast("ObjectStorage", files),
        interval=timedelta(hours=24),
        older_than_days=30,
        limit=1000,
    )
    return {CONTEXT_CORPUS_RETENTION: retention}


async def _stored(database: Database, digest: str | None, *, text: str | None = None) -> uuid.UUID:
    """An upload as the version before the column left it."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="paper.pdf",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            content_sha256=digest,
        )
        if text is not None:
            await corpus.add_chunk(
                session,
                document,
                body=text,
                order_index=0,
                page=1,
                bbox={"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9},
                english_configuration="english",
                arabic_configuration="arabic",
            )
        return document.id


async def _stated(database: Database, document_id: uuid.UUID) -> list[str] | None:
    async with database.session() as session:
        return (await session.get_one(CorpusDocument, document_id)).stated_dois


async def test_files_stored_without_their_dois_are_read_where_they_are(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """From the file's text layer, and for a scan from the text an engine has already read. No
    engine, provider or charge is in reach of the job: its context is the database and the
    bucket."""
    printed = born_digital_pdf(["doi: 10.5555/private.printed", "A paper of a student's own."])
    scan, notes = imageless_pdf(), b"10.5555/private.notes is not a PDF"
    unreadable = b"%PDF-1.7 and nothing else"
    files = _Files(printed, scan, notes, unreadable)
    expected = {
        await _stored(database, sha256_digest(printed)): ["10.5555/private.printed"],
        await _stored(database, sha256_digest(scan), text="doi: 10.5555/private.scanned"): [
            "10.5555/private.scanned"
        ],
        await _stored(database, sha256_digest(notes), text="10.5555/private.notes"): [],
        await _stored(database, sha256_digest(unreadable)): [],
        await _stored(database, "0" * 64): [],
        await _stored(database, None): None,
    }
    caplog.set_level(logging.DEBUG)

    assert await read_stated_dois(_reading(database, files)) == 5

    assert {item: await _stated(database, item) for item in expected} == expected
    assert not [record for record in caplog.records if "private" in str(vars(record))]
    assert await read_stated_dois(_reading(database, files)) == 0


async def test_a_file_the_bucket_does_not_give_waits_and_holds_up_no_other(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = (born_digital_pdf([f"doi: 10.5555/{name}"]) for name in ("one", "two"))
    waiting = await _stored(database, sha256_digest(first))
    other = await _stored(database, sha256_digest(second))
    down = _Files(first, second, down=_address(sha256_digest(first)))

    assert await read_stated_dois(_reading(database, down)) == 1
    assert await _stated(database, waiting) is None
    assert await _stated(database, other) == ["10.5555/two"]
    assert "the next run tries again" in caplog.text

    assert await read_stated_dois(_reading(database, _Files(first, second))) == 1
    assert await _stated(database, waiting) == ["10.5555/one"]


async def test_the_files_already_stored_are_read_once_every_service_is_deployed(
    database: Database,
) -> None:
    now = datetime.now(UTC)
    await ensure_corpus_schedules(database, now)
    async with database.session() as session:
        due = await session.scalar(
            select(DueWork.next_run_at).where(DueWork.kind == READ_STATED_DOIS)
        )
    assert due is not None
    assert due == now + STATED_DOIS_DELAY
