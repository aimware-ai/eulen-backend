"""A paper found under a number, and filed under the DOI a stored record lends it (§32.161): the
document of that DOI is every student's, and the number may be an index's mistake."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from eulen.data.engine import Database
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.models import document_identity
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.knowledge.sources import SourceRequest
from tests.eulen.knowledge.external import test_hierarchy
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone

DOI = "10.1016/j.article.2020.01"
ARTICLE = document_identity(f"doi:{DOI}")
TITLE = "Mitosis in plant cells"
TEXT = "Mitosis separates the chromosomes of a plant cell into two identical sets."
OTHER_TITLE = "Soil salinity in the Jordan Valley"
OTHER_TEXT = "Salinity rose over twenty years in the soils that were irrigated, and then it fell."

BY_DOI = CredibilitySignals(doi=DOI)
NUMBERS = [
    pytest.param({"openalex": "W1"}, id="OpenAlex"),
    pytest.param({"pmid": "77"}, id="PMID"),
]

pytestmark = pytest.mark.usefixtures("every_provider_planned")


def _found(signals: CredibilitySignals, title: str, text: str) -> ExternalCandidate:
    assert signals.key is not None
    return replace(candidate(signals.key, title=title, text=text), signals=signals)


async def _linked(database: Database, number: dict[str, str]) -> None:
    """The stored record that lends its DOI to whatever is found under this number."""
    async with database.session() as session:
        await CredibilityStore().record(
            session, [CredibilitySignals(doi=DOI, external_ids=number)], now=datetime.now(UTC)
        )


async def _search(database: Database, *found: ExternalCandidate) -> list[tuple[str, str]]:
    """The title and text of every passage a question is answered from."""
    rung = test_hierarchy.academic(
        test_hierarchy.StubProvider("arxiv", candidates=found), database=database
    )
    outcome = await rung.search(
        SourceRequest(
            query="how does mitosis separate chromosomes",
            language="en",
            embedding=None,
            wanted=8,
            deadline_seconds=5.0,
            user_id=uuid.uuid4(),
        )
    )
    return [(passage.document_title, passage.text) for passage in outcome.passages]


async def _stored(database: Database) -> tuple[str, bool, list[str], int]:
    """The article's title, its preprint label, its current text, and how many chunks it has had."""
    async with database.session() as session:
        document = await session.get_one(CorpusDocument, ARTICLE)
        chunks = (
            await session.execute(
                select(CorpusChunk.text, CorpusChunk.superseded_at).where(
                    CorpusChunk.document_id == ARTICLE
                )
            )
        ).all()
        current = [text for text, superseded_at in chunks if superseded_at is None]
        return document.title, document.preprint, current, len(chunks)


@pytest.mark.parametrize("number", NUMBERS)
async def test_another_paper_with_its_number_neither_changes_nor_stands_for_a_stored_one(
    database: Database, number: dict[str, str]
) -> None:
    """The stored text would be given on the score the other paper earned, so nothing is given."""
    article = _found(BY_DOI, TITLE, TEXT)
    await write_alone(database, article)
    await _linked(database, number)
    other = _found(CredibilitySignals(external_ids=number), OTHER_TITLE, OTHER_TEXT)

    assert await _search(database, other) == []
    assert await _stored(database) == (TITLE, False, [TEXT], 1)

    # What made the mistake last: the text of its own came back, and was taken for an old one.
    assert await _search(database, article) == [(TITLE, TEXT)]
    assert await _stored(database) == (TITLE, False, [TEXT], 1)


@pytest.mark.parametrize("number", NUMBERS)
async def test_a_stored_paper_found_by_its_number_is_answered_from_what_is_stored(
    database: Database, number: dict[str, str]
) -> None:
    await write_alone(database, _found(BY_DOI, TITLE, TEXT))
    await _linked(database, number)
    printed = _found(
        CredibilitySignals(external_ids=number), f"{TITLE.upper()}.", f"ABSTRACT: {TEXT}"
    )

    assert await _search(database, printed) == [(TITLE, TEXT)]
    assert await _stored(database) == (TITLE, False, [TEXT], 1)


@pytest.mark.parametrize("number", NUMBERS)
async def test_a_paper_not_yet_stored_is_filed_under_the_doi_and_corrected_by_it(
    database: Database, number: dict[str, str]
) -> None:
    await _linked(database, number)
    other = _found(CredibilitySignals(external_ids=number), OTHER_TITLE, OTHER_TEXT)

    assert await _search(database, other) == [(OTHER_TITLE, OTHER_TEXT)]
    assert await _stored(database) == (OTHER_TITLE, False, [OTHER_TEXT], 1)

    assert await _search(database, _found(BY_DOI, TITLE, TEXT)) == [(TITLE, TEXT)]
    assert await _stored(database) == (TITLE, False, [TEXT], 2)


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("number_first", [True, False])
@pytest.mark.parametrize("number", NUMBERS)
async def test_one_found_by_its_doi_and_by_its_number_keeps_what_the_doi_gave(
    database: Database, number: dict[str, str], number_first: bool, stored: bool
) -> None:
    """The longer text is taken of two that were each found under the DOI, and only then."""
    article = _found(BY_DOI, TITLE, TEXT)
    if stored:
        await write_alone(database, article)
    await _linked(database, number)
    other = _found(CredibilitySignals(external_ids=number), OTHER_TITLE, OTHER_TEXT)
    found = (other, article) if number_first else (article, other)

    assert await _search(database, *found) == [(TITLE, TEXT)]
    assert await _stored(database) == (TITLE, False, [TEXT], 1)


@pytest.mark.parametrize("number", NUMBERS)
async def test_a_paper_found_with_its_own_doi_still_brings_it_up_to_date(
    database: Database, number: dict[str, str]
) -> None:
    await write_alone(database, _found(BY_DOI, TITLE, TEXT))
    await _linked(database, number)
    corrected = f"{TEXT} A correction was added."
    found = _found(
        CredibilitySignals(doi=DOI, external_ids=number), f"{TITLE}: corrected", corrected
    )

    assert await _search(database, found) == [(f"{TITLE}: corrected", corrected)]
    assert await _stored(database) == (f"{TITLE}: corrected", False, [corrected], 2)


@pytest.mark.parametrize("digested", [True, False])
async def test_a_lent_doi_leaves_the_label_too_and_a_text_stored_before_digests(
    database: Database, digested: bool
) -> None:
    await write_alone(database, _found(BY_DOI, TITLE, TEXT))
    async with database.session() as session:
        values = {"preprint": True} | ({} if digested else {"content_sha256": None})
        await session.execute(
            update(CorpusDocument).where(CorpusDocument.id == ARTICLE).values(**values)
        )
    await _linked(database, {"pmid": "77"})
    found = _found(CredibilitySignals(external_ids={"pmid": "77"}), TITLE, OTHER_TEXT)

    assert await _search(database, replace(found, registrant_preprint=False)) == [(TITLE, TEXT)]
    assert await _stored(database) == (TITLE, True, [TEXT], 1)
