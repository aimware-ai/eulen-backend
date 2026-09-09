"""§16.1's dedup rule, exercised against a real Postgres: by DOI, then by normalised
title+year, both scoped to the importing student alone.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from eulen.workspace.models import (
    LibraryItem,
    LibraryItemKind,
    ReferenceImportRecord,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import service as reference_service
from eulen.workspace.reference_manager.entries import Author, ImportedEntry

pytestmark = pytest.mark.usefixtures("database")


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


ENTRY = ImportedEntry(
    title="The Structure of Scientific Revolutions",
    authors=(Author(given="Thomas", family="Kuhn"),),
    year=1962,
    doi="10.7208/chicago/9780226458106.001.0001",
    venue="University of Chicago Press",
)


async def test_a_new_entry_creates_a_library_item_and_a_paper_document(
    session: AsyncSession,
) -> None:
    user = await _user(session)

    result = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    await session.commit()

    assert result.imported == 1
    assert result.skipped_duplicates == 0

    items = (
        (await session.execute(select(LibraryItem).where(LibraryItem.user_id == user.id)))
        .scalars()
        .all()
    )
    assert len(items) == 1
    assert items[0].kind is LibraryItemKind.REFERENCE_IMPORT

    document = await session.get(CorpusDocument, items[0].id)
    assert document is not None
    assert document.kind is DocumentKind.PAPER
    assert document.owner_user_id == user.id

    chunks = (
        (await session.execute(select(CorpusChunk).where(CorpusChunk.document_id == document.id)))
        .scalars()
        .all()
    )
    assert len(chunks) == 1
    assert "The Structure of Scientific Revolutions" in chunks[0].text


async def test_the_same_doi_imported_twice_is_deduplicated(session: AsyncSession) -> None:
    user = await _user(session)

    first = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    second = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.MENDELEY,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    await session.commit()

    assert first.imported == 1
    assert second.imported == 0
    assert second.skipped_duplicates == 1

    records = (
        (
            await session.execute(
                select(ReferenceImportRecord).where(ReferenceImportRecord.user_id == user.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(records) == 1


async def test_matching_title_and_year_with_no_doi_is_deduplicated(session: AsyncSession) -> None:
    user = await _user(session)
    no_doi = ImportedEntry(title="A Title With No DOI", year=2020)
    same_title_different_case = ImportedEntry(title="a title with no doi", year=2020)

    first = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(no_doi,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    second = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(same_title_different_case,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    assert first.imported == 1
    assert second.skipped_duplicates == 1


async def test_two_different_students_importing_the_same_doi_each_get_their_own_item(
    session: AsyncSession,
) -> None:
    first_user = await _user(session)
    second_user = await _user(session)

    await reference_service.import_entries(
        session,
        owner_user_id=first_user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    result = await reference_service.import_entries(
        session,
        owner_user_id=second_user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=(ENTRY,),
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    assert result.imported == 1
    assert result.skipped_duplicates == 0


async def test_max_entries_bounds_one_import_run(session: AsyncSession) -> None:
    user = await _user(session)
    entries = tuple(ImportedEntry(title=f"Paper {index}", year=2020 + index) for index in range(5))

    result = await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=entries,
        max_entries=2,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    assert result.imported == 2
