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

import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, StoredObject
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.jobs import (
    CONTEXT_CORPUS_RETENTION,
    CorpusRetention,
    sweep_superseded_chunks,
)
from eulen.knowledge.models import CorpusChunk, DocumentKind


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
