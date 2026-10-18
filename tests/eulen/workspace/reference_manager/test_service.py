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
from eulen.workspace.reference_manager.entries import UNTITLED, Author, ImportedEntry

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


# ------------------------------------------------- when title and year are not enough ---


async def _import(
    session: AsyncSession, user: User, *entries: ImportedEntry
) -> reference_service.ImportResult:
    return await reference_service.import_entries(
        session,
        owner_user_id=user.id,
        vendor=ReferenceManagerVendor.ZOTERO,
        entries=entries,
        max_entries=10,
        english_configuration="english",
        arabic_configuration="arabic",
    )


async def test_two_records_with_different_dois_are_two_works_however_alike_their_titles(
    session: AsyncSession,
) -> None:
    """A DOI names one work, so when both records carry one the title and year have nothing to
    add. Shannon's 1948 paper has a DOI per part, and the two parts share a title and a year."""
    user = await _user(session)
    part_one = ImportedEntry(
        title="A Mathematical Theory of Communication",
        authors=(Author(family="Shannon"),),
        year=1948,
        doi="10.1002/j.1538-7305.1948.tb00917.x",
    )
    part_two = ImportedEntry(
        title="A Mathematical Theory of Communication",
        authors=(Author(family="Shannon"),),
        year=1948,
        doi="10.1002/j.1538-7305.1948.tb01338.x",
    )

    result = await _import(session, user, part_one, part_two)

    assert result.imported == 2
    assert result.skipped_duplicates == 0


async def test_a_record_with_a_doi_still_matches_one_without_by_title_and_year(
    session: AsyncSession,
) -> None:
    """The same paper synced from two vendors must still be one entry when only one of them
    knows its DOI — the DOI check vetoes a conflict, never the lack of a value."""
    user = await _user(session)
    with_doi = ImportedEntry(
        title="Self-Efficacy: Toward a Unifying Theory", year=1977, doi="10.1037/0033-295x.84.2.191"
    )
    without_doi = ImportedEntry(title="Self-efficacy: toward a unifying theory", year=1977)

    result = await _import(session, user, with_doi, without_doi)

    assert result.imported == 1
    assert result.skipped_duplicates == 1


async def test_records_with_no_title_are_not_one_record(session: AsyncSession) -> None:
    """Every adapter names a title-less record the same placeholder, so matching on it merged
    every untitled record a student had into the first."""
    user = await _user(session)
    first = ImportedEntry(title=UNTITLED, authors=(Author(literal="Kuhn, T."),), year=2020)
    second = ImportedEntry(title=UNTITLED, authors=(Author(literal="Popper, K."),), year=2020)
    blank = ImportedEntry(title="  ??? ", year=2020)

    result = await _import(session, user, first, second, blank)

    assert result.imported == 3
    assert result.skipped_duplicates == 0


async def test_a_generic_title_from_two_different_authors_is_two_records(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    one = ImportedEntry(
        title="Introduction", authors=(Author(given="Thomas", family="Kuhn"),), year=2020
    )
    other = ImportedEntry(
        title="Introduction", authors=(Author(literal="Popper, Karl"),), year=2020
    )

    result = await _import(session, user, one, other)

    assert result.imported == 2
    assert result.skipped_duplicates == 0


@pytest.mark.parametrize(
    ("held", "incoming"),
    [
        (Author(given="Thomas", family="Kuhn"), Author(literal="Kuhn, Thomas S.")),
        (Author(literal="Thomas S. Kuhn"), Author(literal="Kuhn, T.")),
        (Author(literal="محمد الغزالي"), Author(literal="الغزالي, محمد")),
    ],
    ids=["split-and-whole", "given-first-and-family-first", "arabic"],
)
async def test_one_work_written_three_ways_by_three_vendors_is_still_one_record(
    session: AsyncSession, held: Author, incoming: Author
) -> None:
    """The author check is on the family name, which each vendor writes in its own order and
    which needs no list of honorifics or particles — so it holds in either script."""
    user = await _user(session)
    first = ImportedEntry(title="A Title With No DOI", authors=(held,), year=2020)
    second = ImportedEntry(title="A Title With No DOI", authors=(incoming,), year=2020)

    result = await _import(session, user, first, second)

    assert result.imported == 1
    assert result.skipped_duplicates == 1


async def test_a_record_with_no_authors_cannot_be_vetoed_by_them(session: AsyncSession) -> None:
    """Hamlet has no DOI and a file import may name no author; title and year decide, as §16.1
    states, because there is nothing for the author check to compare."""
    user = await _user(session)
    named = ImportedEntry(title="Hamlet", authors=(Author(family="Shakespeare"),), year=1603)
    anonymous = ImportedEntry(title="Hamlet", year=1603)

    result = await _import(session, user, named, anonymous)

    assert result.imported == 1
    assert result.skipped_duplicates == 1


@pytest.mark.parametrize(
    ("doi", "preprint"),
    [
        ("10.48550/arxiv.2403.00001", True),
        ("https://doi.org/10.2139/SSRN.1234567", True),
        ("10.1016/j.cell.2024.01.001", False),
        (None, False),
    ],
    ids=["arxiv", "ssrn-in-resolver-form", "journal-article", "no-doi"],
)
async def test_an_imported_reference_is_recorded_as_a_preprint_when_its_doi_says_so(
    session: AsyncSession, doi: str | None, preprint: bool
) -> None:
    """An imported arXiv record is the same kind of source as one an academic rung retrieved,
    so the Library describes it the same way when it serves it back (§22.4)."""
    user = await _user(session)

    await _import(session, user, ImportedEntry(title="A reference", year=2024, doi=doi))

    document = (
        await session.execute(select(CorpusDocument).where(CorpusDocument.owner_user_id == user.id))
    ).scalar_one()
    assert document.preprint is preprint
