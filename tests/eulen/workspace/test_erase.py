"""The operator's erasure: the one path that destroys Library content (§4.6, §16.1).

A student's delete hides and keeps (`library.remove_item`), because user content is retained
indefinitely (§4.17). What remains is a legitimate deletion request — a takedown, unlawful content,
a verified request — and that is `eulen.workspace.erase`, run by a person with the production
credentials. These tests hold it to what it promises: it erases what it was pointed at and nothing
else, by item or by content across accounts; it deletes an object only once nothing names it; it
reports what it could not do rather than claiming it; and it records who asked and why.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, content_addressed_key
from eulen.knowledge import corpus
from eulen.knowledge.ingestion.staging import staged_key
from eulen.knowledge.models import CorpusChunk, CorpusDocument, CorpusPageImage, DocumentKind
from eulen.workspace import erase, library
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind

pytestmark = pytest.mark.usefixtures("database")

OPERATOR = "ops@aimware.test"
REASON = "Takedown request T-1042"


class RecordingStorage:
    """The bucket, as the erasure sees it: deletes are recorded, and a key can refuse."""

    def __init__(self, *, refusing: tuple[str, ...] = ()) -> None:
        self._refusing = set(refusing)
        self.deleted: list[str] = []
        self.pages_written = datetime.now(UTC) - timedelta(days=30)

    def is_configured(self) -> bool:
        return True

    async def written_at(self, _key: str) -> datetime:
        return self.pages_written

    async def delete(self, key: str) -> None:
        if key in self._refusing:
            raise OSError("the store refused the delete")
        self.deleted.append(key)


def _bucket(storage: RecordingStorage) -> ObjectStorage:
    return cast(ObjectStorage, storage)


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


async def _student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _upload(database: Database, owner: uuid.UUID, digest: str) -> uuid.UUID:
    """One student's ingested upload of the file with `digest`: the item, its document, a chunk."""
    item_id = uuid.uuid4()
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Lecture 4",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner,
            document_id=item_id,
        )
        await corpus.add_chunk(
            session,
            document,
            body="Mitosis separates the chromosomes into two identical sets.",
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        session.add(
            LibraryItem(
                id=item_id,
                user_id=owner,
                kind=LibraryItemKind.UPLOAD,
                title="Lecture 4",
                mime="application/pdf",
                bytes=2048,
                sha256=digest,
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                ingest_status=LibraryIngestStatus.READY,
            )
        )
    return item_id


async def _exists(database: Database, item_id: uuid.UUID) -> bool:
    async with database.session() as session:
        return await session.get(LibraryItem, item_id) is not None


async def test_an_item_is_erased_with_its_data_and_the_object_it_alone_named(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    owner = await _student(database)
    digest = _digest("lecture-4")
    item_id = await _upload(database, owner, digest)
    storage = RecordingStorage()

    with caplog.at_level(logging.INFO, logger=erase.__name__):
        result = await erase.erase(
            database, _bucket(storage), operator=OPERATOR, reason=REASON, item_ids=(item_id,)
        )

    assert result.erased == (item_id,)
    assert result.complete
    assert storage.deleted == [
        staged_key(item_id),
        content_addressed_key(StoragePrefix.ATTACHMENT, digest),
    ]
    async with database.session() as session:
        assert await session.get(LibraryItem, item_id) is None
        assert await session.get(CorpusDocument, item_id) is None
        chunks = await session.execute(
            select(CorpusChunk).where(CorpusChunk.document_id == item_id)
        )
        assert chunks.scalars().all() == []
    # Who asked, and why, is on the record for every item the run erased.
    [audit] = [record for record in caplog.records if record.getMessage() == "Library item erased"]
    assert audit.__dict__["operator"] == OPERATOR
    assert audit.__dict__["erasure_reason"] == REASON
    assert audit.__dict__["library_item_id"] == str(item_id)


@pytest.mark.parametrize(("days", "goes"), [(13, False), (15, True)])
async def test_a_page_image_written_lately_is_left_to_the_sweep(
    database: Database, days: int, goes: bool
) -> None:
    """Someone else reading the same file has stored the same page, and named it nowhere yet."""
    item_id = await _upload(database, await _student(database), _digest(f"scan-{days}"))
    page = content_addressed_key(StoragePrefix.PAGE_IMAGE, _digest(f"page-{days}"))
    async with database.session() as session:
        session.add(
            CorpusPageImage(document_id=item_id, page=1, storage_key=page, width=1, height=1)
        )
    storage = RecordingStorage()
    storage.pages_written = datetime.now(UTC) - timedelta(days=days)

    result = await erase.erase(
        database, _bucket(storage), operator=OPERATOR, reason=REASON, item_ids=(item_id,)
    )

    assert result.complete
    assert (page in storage.deleted) is goes
    assert result.objects_waiting == (() if goes else (page,))


async def test_a_removed_item_is_still_erasable(database: Database) -> None:
    """Removal keeps the rows (§4.6), so a takedown has to reach a removed item too — otherwise a
    student could keep content out of an erasure by removing it first."""
    owner = await _student(database)
    item_id = await _upload(database, owner, _digest("removed"))
    async with database.session() as session:
        await library.remove_item(session, owner, item_id)

    result = await erase.erase(
        database, _bucket(RecordingStorage()), operator=OPERATOR, reason=REASON, item_ids=(item_id,)
    )

    assert result.erased == (item_id,)
    assert not await _exists(database, item_id)


async def test_a_digest_erases_every_accounts_copy_and_the_shared_object_once(
    database: Database,
) -> None:
    """A takedown is about content: one content-addressed object, every Library item that holds
    it, whoever uploaded it — and the object goes once, after the last item naming it."""
    digest = _digest("shared-slides")
    first = await _upload(database, await _student(database), digest)
    second = await _upload(database, await _student(database), digest)
    unrelated = await _upload(database, await _student(database), _digest("something-else"))
    storage = RecordingStorage()

    result = await erase.erase(
        database, _bucket(storage), operator=OPERATOR, reason=REASON, digest=digest
    )

    assert set(result.erased) == {first, second}
    assert sorted(storage.deleted) == sorted(
        [
            staged_key(first),
            staged_key(second),
            content_addressed_key(StoragePrefix.ATTACHMENT, digest),
        ]
    )
    assert result.objects_kept == ()
    assert await _exists(database, unrelated)


async def test_content_a_chat_still_carries_is_kept_and_reported(database: Database) -> None:
    """The Library's copies go; a conversation's attachment is not the Library's to destroy, so
    the object stays — and the run says so instead of claiming it was deleted."""
    owner = await _student(database)
    digest = _digest("sent-in-chat")
    item_id = await _upload(database, owner, digest)
    key = content_addressed_key(StoragePrefix.ATTACHMENT, digest)
    async with database.session() as session:
        session.add(
            Attachment(
                id=uuid.uuid4(),
                owner_user_id=owner,
                filename="lecture-4.pdf",
                storage_key=key,
                mime="application/pdf",
                bytes=2048,
                sha256=digest,
                ingest_status=IngestStatus.READY,
            )
        )
    storage = RecordingStorage()

    result = await erase.erase(
        database, _bucket(storage), operator=OPERATOR, reason=REASON, digest=digest
    )

    assert result.erased == (item_id,)
    assert storage.deleted == [staged_key(item_id)]
    assert result.objects_kept == (key,)


async def test_a_document_its_owner_also_bookmarked_is_erased_with_the_bookmark(
    database: Database,
) -> None:
    owner = await _student(database)
    item_id = await _upload(database, owner, _digest("bookmarked"))
    async with database.session() as session:
        bookmark = (await library.create_bookmark(session, owner, document_id=item_id)).item.id

    result = await erase.erase(
        database, _bucket(RecordingStorage()), operator=OPERATOR, reason=REASON, item_ids=(item_id,)
    )

    assert result.erased == (item_id,)
    assert not await _exists(database, item_id)
    assert not await _exists(database, bookmark)


async def test_a_run_that_stops_has_deleted_the_bytes_of_every_item_it_erased(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once an item's rows are gone nothing names its file, so no later run could find it."""
    owner = await _student(database)
    digests = {await _upload(database, owner, digest): digest for digest in map(_digest, "ab")}
    first, second = sorted(digests)
    erase_item = library.erase_item

    async def failing(session: AsyncSession, owner_id: uuid.UUID, item_id: uuid.UUID) -> object:
        if item_id == second:
            raise RuntimeError("the database went away")
        return await erase_item(session, owner_id, item_id)

    monkeypatch.setattr(library, "erase_item", failing)
    storage = RecordingStorage()

    with pytest.raises(RuntimeError):
        await erase.erase(
            database, _bucket(storage), operator=OPERATOR, reason=REASON, item_ids=(first, second)
        )

    assert not await _exists(database, first)
    assert content_addressed_key(StoragePrefix.ATTACHMENT, digests[first]) in storage.deleted
    assert await _exists(database, second)


async def test_an_unknown_id_is_reported_and_the_rest_still_run(database: Database) -> None:
    owner = await _student(database)
    item_id = await _upload(database, owner, _digest("known"))
    unknown = uuid.uuid4()

    result = await erase.erase(
        database,
        _bucket(RecordingStorage()),
        operator=OPERATOR,
        reason=REASON,
        item_ids=(unknown, item_id),
    )

    assert result.erased == (item_id,)
    assert result.not_found == (unknown,)
    assert not result.complete


async def test_an_object_the_store_refuses_is_reported_not_claimed(database: Database) -> None:
    owner = await _student(database)
    digest = _digest("stubborn")
    item_id = await _upload(database, owner, digest)
    key = content_addressed_key(StoragePrefix.ATTACHMENT, digest)

    result = await erase.erase(
        database,
        _bucket(RecordingStorage(refusing=(key,))),
        operator=OPERATOR,
        reason=REASON,
        item_ids=(item_id,),
    )

    # The rows are gone either way; the bytes are what the operator still has to remove.
    assert result.erased == (item_id,)
    assert result.objects_deleted == (staged_key(item_id),)
    assert result.objects_failed == (key,)
    assert not result.complete


@pytest.mark.parametrize(
    ("operator", "reason", "item_ids", "digest"),
    [
        ("", REASON, (uuid.uuid4(),), None),
        (OPERATOR, "  ", (uuid.uuid4(),), None),
        (OPERATOR, REASON, (), None),
        (OPERATOR, REASON, (uuid.uuid4(),), _digest("both")),
    ],
    ids=["no-operator", "no-reason", "no-target", "two-targets"],
)
async def test_an_erasure_must_say_who_why_and_exactly_what(
    database: Database,
    operator: str,
    reason: str,
    item_ids: tuple[uuid.UUID, ...],
    digest: str | None,
) -> None:
    with pytest.raises(ValueError):
        await erase.erase(
            database,
            _bucket(RecordingStorage()),
            operator=operator,
            reason=reason,
            item_ids=item_ids,
            digest=digest,
        )


async def test_a_digest_that_is_not_one_is_refused(database: Database) -> None:
    with pytest.raises(ValueError, match="SHA-256"):
        await erase.erase(
            database,
            _bucket(RecordingStorage()),
            operator=OPERATOR,
            reason=REASON,
            digest="not-a-digest",
        )
