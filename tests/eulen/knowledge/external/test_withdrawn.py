"""Which stored documents may not be used again, because their papers have been retracted since
(`retraction.withdrawn`, §32.164): against real Postgres, by the names the paper goes by."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import update

from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge import retraction
from eulen.knowledge.external import candidate_ranking
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.workspace.models import LibraryItem, LibraryItemKind
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone

DOI = "10.1016/j.withdrawn.2020.01"


async def _stored(database: Database, item: ExternalCandidate) -> uuid.UUID:
    return (await write_alone(database, item))[0].document_id


async def _retract(database: Database, *works: CredibilitySignals) -> None:
    async with database.session() as session:
        await CredibilityStore().record(session, works, now=datetime.now(UTC))


async def _saved_by(
    database: Database, document_id: uuid.UUID, *, deleted: bool = False
) -> uuid.UUID:
    """A student who has this document in their Library, or had."""
    async with database.session() as session:
        student = User(email=f"reader-{uuid.uuid4().hex[:8]}@example.edu.jo")
        session.add(student)
        await session.flush()
        session.add(
            LibraryItem(
                user_id=student.id,
                kind=LibraryItemKind.BOOKMARK,
                title="A saved paper",
                bookmarked_document_id=document_id,
                deleted_at=datetime.now(UTC) if deleted else None,
            )
        )
        return student.id


async def test_a_paper_retracted_since_it_was_stored_is_withdrawn_and_no_other(
    database: Database,
) -> None:
    paper = await _stored(database, candidate("openalex:W77"))
    page = await _stored(database, candidate(f"url:https://doi.org/{DOI}", kind=DocumentKind.WEB))
    sound = await _stored(database, candidate("doi:10.1/sound"))
    documents = {paper, page, sound}

    assert await retraction.withdrawn(database, documents, user_id=None) == set()

    # Learnt under the paper's DOI, by a provider that knows its other number too.
    await _retract(
        database, CredibilitySignals(doi=DOI, external_ids={"openalex": "W77"}, retracted=True)
    )

    assert await retraction.withdrawn(database, documents, user_id=None) == {paper, page}
    assert await retraction.withdrawn(database, {sound}, user_id=None) == set()
    assert await retraction.withdrawn(database, (), user_id=None) == set()


async def test_a_passage_from_inside_a_paper_is_withdrawn_with_it(database: Database) -> None:
    """It is stored under an identity of its own, and named by its paper."""
    signals = CredibilitySignals(doi=DOI)
    inside = ExternalCandidate(
        canonical_id=f"doi:{DOI}#passage",
        title="A paper",
        text="What its fourth section says.",
        language="en",
        kind=DocumentKind.PAPER,
        url="",
        signals=signals,
    )
    document = await _stored(database, inside)
    await _retract(database, CredibilitySignals(doi=DOI, retracted=True))

    assert await retraction.withdrawn(database, {document}, user_id=None) == {document}


@pytest.mark.parametrize(
    ("name", "known_by"),
    [
        ("pmcid:PMC7", CredibilitySignals(external_ids={"pmcid": "7"}, retracted=True)),
        ("doi:10.1/ABC", CredibilitySignals(doi="10.1/abc", retracted=True)),
        ("doi:10.1/abc ", CredibilitySignals(doi="10.1/abc", retracted=True)),
        ("openalex: W7 ", CredibilitySignals(external_ids={"openalex": "W7"}, retracted=True)),
    ],
)
async def test_a_name_is_read_in_the_spelling_retractions_are_kept_under(
    database: Database, name: str, known_by: CredibilitySignals
) -> None:
    paper = await _stored(database, candidate("doi:10.1/held"))
    async with database.session() as session:
        await session.execute(update(CorpusDocument).values(source_name=name))
    await _retract(database, known_by)

    assert await retraction.withdrawn(database, {paper}, user_id=None) == {paper}


async def test_a_name_that_names_no_paper_is_not_withdrawn(database: Database) -> None:
    paper = await _stored(database, candidate("doi:10.1/held"))
    async with database.session() as session:
        await session.execute(update(CorpusDocument).values(source_name="doi:not one"))

    assert await retraction.withdrawn(database, {paper}, user_id=None) == set()


async def test_a_retraction_still_to_be_stored_counts(database: Database) -> None:
    paper = await _stored(database, candidate(f"doi:{DOI}"))
    candidate_ranking._unfiled.append(CredibilitySignals(doi=DOI, retracted=True))

    assert await retraction.withdrawn(database, {paper}, user_id=None) == {paper}


async def test_a_paper_the_student_saved_is_served_as_it_was(database: Database) -> None:
    """What becomes of one is not decided, so nothing here changes it, for that student alone."""
    paper = await _stored(database, candidate(f"doi:{DOI}"))
    await _retract(database, CredibilitySignals(doi=DOI, retracted=True))
    keeper = await _saved_by(database, paper)
    former = await _saved_by(database, paper, deleted=True)

    assert await retraction.withdrawn(database, {paper}, user_id=keeper) == set()
    for other in (former, uuid.uuid4(), None):
        assert await retraction.withdrawn(database, {paper}, user_id=other) == {paper}


async def test_a_document_stored_without_a_name_is_named_when_it_is_found_again(
    database: Database,
) -> None:
    item = candidate(f"doi:{DOI}")
    paper = await _stored(database, item)
    async with database.session() as session:
        await session.execute(update(CorpusDocument).values(source_name=None))
    await _retract(database, CredibilitySignals(doi=DOI, retracted=True))
    assert await retraction.withdrawn(database, {paper}, user_id=None) == set()

    await write_alone(database, item)

    assert await retraction.withdrawn(database, {paper}, user_id=None) == {paper}
