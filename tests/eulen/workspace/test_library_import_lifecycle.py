"""Erasing an imported Library item releases the record that deduplicates it (§16.1, §32.53).

**The regression this file exists for.** Dedup reads `reference_import_records`, and deleting
the Library item left its record behind — so the entry was counted as a duplicate for ever and
could never be imported again, while the student's imported metadata stayed on file after they
had deleted the entry that held it. Erasure (`library.erase_item`) is the student saying they
no longer have it. The reversible removal (`library.remove_item`) keeps the record on purpose,
so the next sync restores the same entry rather than importing a second copy.

**And what must not change.** A bookmark owns nothing, so erasing one removes only the
pointer; the document it names belongs to the corpus and to whoever else saved it too.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge import corpus
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.workspace import library
from eulen.workspace.models import (
    LibraryItem,
    LibraryItemKind,
    ReferenceImportRecord,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import service as reference_service
from eulen.workspace.reference_manager.entries import Author, ImportedEntry

pytestmark = pytest.mark.usefixtures("database")

ENTRY = ImportedEntry(
    title="The Structure of Scientific Revolutions",
    authors=(Author(given="Thomas", family="Kuhn"),),
    year=1962,
    doi="10.7208/chicago/9780226458106.001.0001",
    venue="University of Chicago Press",
)


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


async def _import(session: AsyncSession, user: User) -> LibraryItem:
    await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    await session.flush()
    found = await session.execute(select(LibraryItem).where(LibraryItem.user_id == user.id))
    return found.scalars().one()


async def test_an_imported_item_carries_a_dedup_record(session: AsyncSession) -> None:
    user = await _user(session)
    item = await _import(session, user)

    assert item.source_record_id is not None
    assert await session.get(ReferenceImportRecord, item.source_record_id) is not None


async def test_erasing_an_imported_item_releases_its_record(session: AsyncSession) -> None:
    user = await _user(session)
    item = await _import(session, user)
    record_id = item.source_record_id
    assert record_id is not None

    await library.erase_item(session, user.id, item.id)
    await session.commit()

    assert await session.get(LibraryItem, item.id) is None
    assert await session.get(ReferenceImportRecord, record_id) is None


async def test_an_erased_import_can_be_imported_again(session: AsyncSession) -> None:
    """The point of releasing the record: "deduplicated by DOI" is a query against that table,
    so leaving the row behind made the entry un-reimportable."""
    user = await _user(session)
    item = await _import(session, user)
    await library.erase_item(session, user.id, item.id)
    await session.commit()

    again = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    assert again.imported == 1
    assert again.skipped_duplicates == 0


async def test_a_second_import_while_the_item_exists_is_still_deduplicated(
    session: AsyncSession,
) -> None:
    """Unchanged: the record still deduplicates while the item it backs is there."""
    user = await _user(session)
    await _import(session, user)

    again = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    assert (again.imported, again.skipped_duplicates) == (0, 1)


async def test_erasing_a_bookmark_removes_only_the_pointer(session: AsyncSession) -> None:
    """A bookmark owns nothing, so the shared document survives — and so does another
    student's bookmark of it."""
    user = await _user(session)
    other = await _user(session)
    document = await corpus.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="A book",
        language="en",
        licence_cleared_at=datetime.now(UTC),
    )
    mine = (await library.create_bookmark(session, user.id, document_id=document.id)).item
    theirs = (await library.create_bookmark(session, other.id, document_id=document.id)).item

    await library.erase_item(session, user.id, mine.id)
    await session.commit()

    assert await session.get(CorpusDocument, document.id) is not None
    assert await session.get(LibraryItem, theirs.id) is not None
    assert await session.get(LibraryItem, mine.id) is None


async def test_erasing_an_upload_removes_the_document_it_owns(session: AsyncSession) -> None:
    """The other side of the same rule: an upload owns its `corpus_documents` row, so the
    content goes with the entry."""
    user = await _user(session)
    item = LibraryItem(
        id=uuid.uuid4(),
        user_id=user.id,
        kind=LibraryItemKind.UPLOAD,
        title="My notes",
    )
    session.add(item)
    await session.flush()
    document = await corpus.add_document(
        session,
        kind=DocumentKind.USER_UPLOAD,
        title="My notes",
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=user.id,
        document_id=item.id,
    )
    assert document.id == item.id
    await session.flush()

    await library.erase_item(session, user.id, item.id)
    await session.commit()

    assert await session.get(CorpusDocument, item.id) is None
