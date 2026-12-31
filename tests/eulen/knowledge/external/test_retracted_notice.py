"""A saved paper is still used once it is retracted, and says so (§32.165): which stored documents
and Library items are known to be of a retracted paper, and that the model is told."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from eulen.accounts.models import User
from eulen.agent import checkpoint
from eulen.data.engine import Database
from eulen.knowledge import corpus, library, passages, retraction, retrieval
from eulen.knowledge.external.credibility import (
    CredibilitySignals,
    CredibilityStore,
    Linked,
    PapersMet,
)
from eulen.knowledge.models import CapabilityState, DocumentKind
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest
from eulen.workspace.models import LibraryItem, LibraryItemKind, ReferenceImportRecord
from tests.eulen.knowledge.external.test_materialise import candidate, write_alone

DOI = "10.1016/j.withdrawn.2020.01"
BODY = "Mitosis separates the chromosomes of a nucleus into two identical sets."


async def _student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        student = User(email=f"reader-{uuid.uuid4().hex[:8]}@example.edu.jo")
        session.add(student)
        await session.flush()
        return student.id


async def _paper(database: Database, doi: str) -> uuid.UUID:
    written = await write_alone(database, candidate(f"doi:{doi}", title=doi, text=BODY))
    return written[0].document_id


async def _own(database: Database, owner: uuid.UUID, **item: Any) -> uuid.UUID:
    """A Library item with a document of its own: an upload, a kept passage or a reference."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Their own",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner,
        )
        await corpus.add_chunk(
            session,
            document,
            body=BODY,
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        session.add(LibraryItem(id=document.id, user_id=owner, title="Their own", **item))
        return document.id


async def _bookmark(database: Database, owner: uuid.UUID, document_id: uuid.UUID) -> uuid.UUID:
    async with database.session() as session:
        item = LibraryItem(
            user_id=owner,
            kind=LibraryItemKind.BOOKMARK,
            title="A saved paper",
            bookmarked_document_id=document_id,
        )
        session.add(item)
        await session.flush()
        return item.id


async def _reference(database: Database, owner: uuid.UUID, **fields: Any) -> uuid.UUID:
    async with database.session() as session:
        record = ReferenceImportRecord(
            user_id=owner,
            title="A reference",
            normalised_title="a reference",
            raw_metadata={},
            **fields,
        )
        session.add(record)
        await session.flush()
        record_id = record.id
    return await _own(
        database, owner, kind=LibraryItemKind.REFERENCE_IMPORT, source_record_id=record_id
    )


async def _kept(database: Database, owner: uuid.UUID, source: uuid.UUID) -> uuid.UUID:
    return await _own(
        database, owner, kind=LibraryItemKind.PINNED_PASSAGE, source_document_id=source
    )


async def _retract(database: Database, doi: str) -> None:
    async with database.session() as session:
        await CredibilityStore().record(
            session, [CredibilitySignals(doi=doi, retracted=True)], now=datetime.now(UTC)
        )


async def test_every_kind_of_item_that_names_its_paper_is_known(database: Database) -> None:
    owner = await _student(database)
    paper = await _paper(database, DOI)
    by_doi = await _reference(database, owner, doi=DOI)
    by_address = await _reference(database, owner, url=f"https://doi.org/{DOI}")
    named = {
        paper,
        by_doi,
        by_address,
        await _bookmark(database, owner, paper),
        await _kept(database, owner, paper),
        await _kept(database, owner, by_doi),
    }
    sound = await _paper(database, "10.1/sound")
    others = {
        sound,
        await _bookmark(database, owner, sound),
        await _reference(database, owner, doi="10.1/sound"),
        await _reference(database, owner),
        await _own(database, owner, kind=LibraryItemKind.UPLOAD),
    }

    async def known() -> set[uuid.UUID]:
        async with database.session() as session:
            return await retraction.retracted(session, named | others)

    assert await known() == set()
    await _retract(database, DOI)
    assert await known() == named


def test_a_paper_that_could_not_be_told_is_left_out_and_never_called_retracted() -> None:
    met, document = PapersMet(), uuid.uuid4()
    met.learn(Linked((), {f"doi:{DOI}"}), ())
    met.give(document, CredibilitySignals(doi=DOI))

    assert met.retracted() == {document}
    assert met.known_retracted() == set()


async def _named(database: Database, owner: uuid.UUID, *items: uuid.UUID) -> SourceOutcome:
    """What the student's own rung answers a question limited to these saved items."""
    rung = library.personal_material(
        database=database,
        reranker=NoReranker(),
        embedding_model=None,
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=50,
        relevance_floor=0.0,
        metering=None,
    )
    return await rung.search(
        SourceRequest(
            query="how does mitosis separate chromosomes",
            language="en",
            embedding=None,
            wanted=8,
            deadline_seconds=5.0,
            user_id=owner,
            scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=items),
        )
    )


async def test_a_saved_paper_is_still_found_and_says_that_it_was_retracted(
    database: Database,
) -> None:
    owner = await _student(database)
    gone, sound = await _paper(database, DOI), await _paper(database, "10.1/sound")
    items = [await _bookmark(database, owner, each) for each in (gone, sound)]
    await _retract(database, DOI)

    outcome = await _named(database, owner, *items)

    assert {p.document_id: p.retracted for p in outcome.passages} == {gone: True, sound: False}


async def test_not_being_able_to_tell_costs_the_turn_nothing(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object) -> set[uuid.UUID]:
        raise ConnectionError("the database is away")

    owner = await _student(database)
    item = await _bookmark(database, owner, await _paper(database, DOI))
    monkeypatch.setattr(retraction, "retracted", broken)

    outcome = await _named(database, owner, item)

    assert [passage.retracted for passage in outcome.passages] == [False]


def _passage(*, retracted: bool = False) -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title="Cells",
        text=BODY,
        disclosure="peer-reviewed or preprint literature",
        score=1.0,
        retracted=retracted,
    )


def test_what_another_source_learns_does_not_take_a_saved_paper_away() -> None:
    saved = _passage(retracted=True)
    papers = PapersMet()
    papers.learn(Linked(), [CredibilitySignals(doi=DOI, retracted=True)])
    papers.give(saved.document_id, CredibilitySignals(doi=DOI))
    outcomes = {
        kind: SourceOutcome(source=kind, rung=0, state=CapabilityState.OK, passages=(saved,))
        for kind in (SourceKind.PERSONAL_MATERIAL, SourceKind.WEB_SEARCH)
    }

    left = retrieval._without_retracted(outcomes, papers)

    assert left[SourceKind.PERSONAL_MATERIAL].passages == (saved,)
    assert left[SourceKind.WEB_SEARCH].passages == ()


@pytest.mark.parametrize("evidence_only", [True, False])
def test_the_model_is_asked_to_say_it_only_where_there_is_something_to_say(
    evidence_only: bool,
) -> None:
    told = passages.block([_passage(), _passage(retracted=True)], evidence_only=evidence_only)
    untold = passages.block([_passage()], evidence_only=evidence_only)

    assert told is not None and untold is not None
    assert passages.RETRACTED_INSTRUCTION in told
    assert "(1) peer-reviewed or preprint literature — Cells" in told
    assert f"(2) peer-reviewed or preprint literature, {passages.RETRACTED_NOTE} — Cells" in told
    assert "retracted" not in untold


def test_research_that_resumes_still_knows_it() -> None:
    for each in (_passage(), _passage(retracted=True)):
        assert checkpoint.passage_from_json(checkpoint.passage_to_json(each)) == each
    before = checkpoint.passage_to_json(_passage())
    del before["retracted"]
    assert checkpoint.passage_from_json(before).retracted is False
