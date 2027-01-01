"""A saved paper is still used once it is retracted, and says so (§32.166): which stored documents
and Library items are known to be of a retracted paper, and that the model is told."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import insert, select, text, update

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
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.models import SourceRecord, document_identity
from eulen.knowledge.models import CapabilityState, CorpusChunk, CorpusDocument, DocumentKind
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.sources import (
    DescentBudget,
    SourceKind,
    SourceOutcome,
    SourceRegistry,
    SourceRequest,
)
from eulen.workspace.models import LibraryItem, LibraryItemKind, ReferenceImportRecord
from tests.eulen.knowledge.external import test_hierarchy, test_papers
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


@pytest.mark.parametrize(
    "address", ["http://[bad", "http://[see note] 10.1/x", "https://\u2100.org/x"]
)
async def test_an_address_nobody_can_read_hides_no_other_papers_retraction(
    database: Database, address: str
) -> None:
    """An imported reference keeps the address it came with, whatever it says."""
    owner = await _student(database)
    unread = await _reference(database, owner, url=address)
    page = await _paper(database, "10.1/page")
    gone = await _reference(database, owner, doi=DOI)
    await _retract(database, DOI)
    async with database.session() as session:
        await session.execute(
            update(CorpusDocument)
            .where(CorpusDocument.id == page)
            .values(source_name=f"url:{address}")
        )

        assert await retraction.retracted(session, {unread, page, gone}) == {gone}


def test_a_shorter_doi_does_not_stand_for_a_longer_one_that_could_not_be_read() -> None:
    """The address names a chapter. The book it begins with is another work, and retracted."""
    met, document = PapersMet(), uuid.uuid4()
    chapter = CredibilitySignals(doi="10.1000/book/chapter")
    book = CredibilitySignals(doi="10.1000/book", retracted=True)
    met.learn(Linked((), {"doi:10.1000/book/chapter"}), [book])
    met.give(document, chapter, book)

    assert met.known_retracted() == set()
    assert met.retracted() == {document}


async def test_every_retracted_paper_of_a_long_list_is_known(database: Database) -> None:
    """More of them than one search of the records reads (`credibility.LINKED_ROWS`)."""
    dois = {uuid.uuid4(): f"10.1/long-{number}" for number in range(2_500)}
    gone = set([*dois][::20])
    now = datetime.now(UTC)
    async with database.session() as session:
        await session.execute(
            insert(CorpusDocument),
            [
                {
                    "id": each,
                    "kind": DocumentKind.PAPER,
                    "title": doi,
                    "language": "en",
                    "source_name": f"doi:{doi}",
                }
                for each, doi in dois.items()
            ],
        )
        await session.execute(
            insert(SourceRecord),
            [
                {"doi": doi, "retracted": each in gone, "fetched_at": now}
                for each, doi in dois.items()
            ],
        )

        assert await retraction.retracted(session, dois.keys()) == gone


@pytest.mark.parametrize("asks", ["select 1 / 0", "select pg_sleep(30)"])
async def test_a_look_up_that_fails_or_hangs_says_nothing_and_keeps_the_callers_transaction(
    database: Database, monkeypatch: pytest.MonkeyPatch, asks: str
) -> None:
    async def broken(session: Any, *_: object, **__: object) -> None:
        await session.execute(text(asks))

    owner = await _student(database)
    paper = await _paper(database, DOI)
    monkeypatch.setattr(retraction, "look_up", broken)
    monkeypatch.setattr(retraction, "NOTE_SECONDS", 0.2)

    async with asyncio.timeout(10), database.session() as session:
        session.add(
            LibraryItem(
                user_id=owner,
                kind=LibraryItemKind.BOOKMARK,
                title="Kept",
                bookmarked_document_id=paper,
            )
        )
        assert await retraction.known(session, {paper}) == set()
        # The caller's own limit is what it was.
        assert await session.scalar(text("show statement_timeout")) != "200ms"

    async with database.session() as session:
        assert await session.scalar(select(LibraryItem.title)) == "Kept"


async def test_what_is_known_is_said_of_an_item_its_transaction_has_just_saved(
    database: Database,
) -> None:
    owner = await _student(database)
    paper = await _paper(database, DOI)
    await _retract(database, DOI)

    async with database.session() as session:
        item = LibraryItem(
            user_id=owner,
            kind=LibraryItemKind.BOOKMARK,
            title="Just saved",
            bookmarked_document_id=paper,
        )
        session.add(item)
        await session.flush()

        assert await retraction.known(session, {item.id}) == {item.id}


async def test_a_note_that_takes_too_long_is_left_off(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(*_: object) -> set[uuid.UUID]:
        await asyncio.sleep(30)
        return set()

    monkeypatch.setattr(retraction, "retracted", slow)
    monkeypatch.setattr(retraction, "NOTE_SECONDS", 0.05)
    shown = (_passage(),)

    async with asyncio.timeout(5):
        assert await retraction.noted(database, shown) == shown


async def _asked_of_everything(
    database: Database, source: Any, user_id: uuid.UUID, *, shared: bool = False
) -> dict[uuid.UUID, bool]:
    """The documents a question limited to nothing is answered from, and whether each says it."""
    registry = SourceRegistry()
    registry.register(source)
    grounding = await retrieval.descend(
        registry,
        request=SourceRequest(
            query="how does mitosis separate chromosomes",
            language="en",
            embedding=None,
            wanted=8,
            deadline_seconds=5.0,
            user_id=user_id,
            shared=shared,
        ),
        budget=DescentBudget(rung_ceiling=8, seconds=5.0),
        eligible=(source.kind,),
        top_k=8,
    )
    return {passage.document_id: passage.retracted for passage in grounding.passages}


@pytest.mark.usefixtures("every_provider_planned")
async def test_a_paper_a_search_finds_is_kept_for_the_student_who_saved_it_and_no_other(
    database: Database,
) -> None:
    """The question names nothing, so only the search of papers can bring it."""
    owner, other = await _student(database), await _student(database)
    gone, sound = await _paper(database, DOI), await _paper(database, "10.1/sound")
    item = await _bookmark(database, owner, gone)
    await _retract(database, DOI)
    found = tuple(test_hierarchy.candidate(doi, doi, BODY) for doi in (DOI, "10.1/sound"))
    provider = test_hierarchy.StubProvider("arxiv", candidates=found)
    rung = test_hierarchy.academic(provider, database=database)

    assert await _asked_of_everything(database, rung, owner) == {gone: True, sound: False}
    assert await _asked_of_everything(database, rung, other) == {sound: False}
    assert await _asked_of_everything(database, rung, owner, shared=True) == {sound: False}

    async with database.session() as session:
        await session.execute(
            update(LibraryItem).where(LibraryItem.id == item).values(deleted_at=datetime.now(UTC))
        )
    assert await _asked_of_everything(database, rung, owner) == {sound: False}


PMID = {"pmid": "77"}
INDEXED = {"openalex": "W1"}
OTHER_DOI = "10.1000/y"
PREPRINT_DOI = "10.1101/2020.01.01.000001"


def _found(signals: CredibilitySignals, title: str) -> ExternalCandidate:
    """A paper as a search finds it, each with a text of its own."""
    assert signals.key is not None
    return replace(candidate(signals.key, title=title, text=f"{title}. {BODY}"), signals=signals)


def _search(*found: ExternalCandidate, database: Database) -> Any:
    provider = test_hierarchy.StubProvider("arxiv", candidates=found)
    return test_hierarchy.academic(provider, database=database)


async def _filed(database: Database, *papers: CredibilitySignals) -> None:
    for paper in papers:
        async with database.session() as session:
            await CredibilityStore().record(session, [paper], now=datetime.now(UTC))


async def _stored(database: Database, document_id: uuid.UUID) -> tuple[object, ...]:
    """Everything of a document that every student is shown."""
    async with database.session() as session:
        document = await session.get_one(CorpusDocument, document_id)
        chunks = await session.execute(
            select(CorpusChunk.id, CorpusChunk.text, CorpusChunk.superseded_at)
            .where(CorpusChunk.document_id == document_id)
            .order_by(CorpusChunk.order_index, CorpusChunk.id)
        )
        return (document.title, document.content_sha256, *chunks.tuples())


@pytest.mark.parametrize("retracted", [True, False])
@pytest.mark.parametrize(
    ("saved_as", "found_as"),
    [
        pytest.param(
            CredibilitySignals(external_ids=PMID),
            CredibilitySignals(doi=OTHER_DOI, external_ids=PMID),
            id="another paper given its PMID by mistake",
        ),
        pytest.param(
            CredibilitySignals(external_ids=PMID),
            CredibilitySignals(doi=PREPRINT_DOI, external_ids=PMID),
            id="a preprint given its article's PMID",
        ),
    ],
)
@pytest.mark.usefixtures("every_provider_planned")
async def test_a_paper_with_the_number_of_a_saved_one_is_not_taken_for_it(
    database: Database,
    saved_as: CredibilitySignals,
    found_as: CredibilitySignals,
    retracted: bool,
) -> None:
    """The document is every student's, so one student's question must not change what it says."""
    owner = await _student(database)
    [saved] = await write_alone(database, _found(saved_as, "Paper X"))
    await _bookmark(database, owner, saved.document_id)
    await _filed(database, replace(saved_as, retracted=retracted))
    before = await _stored(database, saved.document_id)

    answered = await _asked_of_everything(
        database, _search(_found(found_as, "Paper Y"), database=database), owner
    )

    itself = document_identity(f"doi:{found_as.doi}")
    assert answered == ({} if retracted else {itself: False})
    assert await _stored(database, saved.document_id) == before


@pytest.mark.usefixtures("every_provider_planned")
async def test_a_preprint_linked_to_a_saved_retracted_article_is_not_taken_for_it(
    database: Database,
) -> None:
    """Its record lends it the article's DOI, and they are two texts."""
    owner = await _student(database)
    [saved] = await write_alone(database, _found(CredibilitySignals(doi=DOI), "The article"))
    await _bookmark(database, owner, saved.document_id)
    await _filed(database, CredibilitySignals(doi=DOI, external_ids=INDEXED, retracted=True))
    before = await _stored(database, saved.document_id)
    preprint = _found(CredibilitySignals(doi=PREPRINT_DOI, external_ids=INDEXED), "The preprint")

    assert await _asked_of_everything(database, _search(preprint, database=database), owner) == {}
    assert await _stored(database, saved.document_id) == before


@pytest.mark.parametrize("alone", [True, False])
@pytest.mark.parametrize(
    "saved_as",
    [
        pytest.param(CredibilitySignals(doi=DOI, external_ids=PMID), id="by a DOI"),
        pytest.param(CredibilitySignals(external_ids=PMID), id="by a PMID"),
    ],
)
@pytest.mark.usefixtures("every_provider_planned")
async def test_a_saved_paper_found_as_it_was_saved_is_kept_whatever_its_record_names_now(
    database: Database, saved_as: CredibilitySignals, alone: bool
) -> None:
    """The retracted record shares its PMID, and has another DOI."""
    owner, other = await _student(database), await _student(database)
    saved_one = _found(saved_as, "Paper X")
    [saved] = await write_alone(database, saved_one)
    await _bookmark(database, owner, saved.document_id)
    flagged = CredibilitySignals(doi=OTHER_DOI, external_ids=PMID, retracted=True)
    await _filed(database, flagged)
    before = await _stored(database, saved.document_id)
    beside = () if alone else (_found(replace(flagged, retracted=False), "Paper Y"),)
    rung = _search(*beside, saved_one, database=database)

    assert await _asked_of_everything(database, rung, owner) == {saved.document_id: True}
    assert await _asked_of_everything(database, rung, other) == {}
    assert await _asked_of_everything(database, rung, owner, shared=True) == {}
    assert await _stored(database, saved.document_id) == before


@pytest.mark.usefixtures("every_provider_planned")
async def test_a_saved_paper_that_is_not_retracted_is_filed_as_it_is_for_everybody(
    database: Database,
) -> None:
    owner, other = await _student(database), await _student(database)
    saved_one = _found(CredibilitySignals(external_ids=PMID), "Paper X")
    [saved] = await write_alone(database, saved_one)
    await _bookmark(database, owner, saved.document_id)
    await _filed(database, CredibilitySignals(doi=DOI, external_ids=PMID))
    rung = _search(saved_one, database=database)

    for asker in (other, owner):
        assert await _asked_of_everything(database, rung, asker) == {
            document_identity(f"doi:{DOI}"): False
        }


async def test_the_index_of_paper_passages_keeps_a_saved_paper_too(database: Database) -> None:
    owner, other = await _student(database), await _student(database)
    gone = await _paper(database, DOI)
    await _bookmark(database, owner, gone)
    await _retract(database, DOI)
    index = test_papers.StubFirecrawl(hits=(test_papers.hit("p1", abstract=BODY, doi=DOI),))
    rung = test_papers.rung(index, database=database)

    assert await _asked_of_everything(database, rung, owner) == {gone: True}
    assert await _asked_of_everything(database, rung, other) == {}
    assert await _asked_of_everything(database, rung, owner, shared=True) == {}


def test_a_saved_paper_another_source_learns_of_is_kept_and_says_so() -> None:
    """The source that found it had answered before. One nobody could read about says nothing."""
    saved, unread, found = _passage(), _passage(), _passage()
    papers = PapersMet()
    papers.saved |= {saved.document_id, unread.document_id}
    papers.learn(Linked((), {"doi:10.1/unread"}), [CredibilitySignals(doi=DOI, retracted=True)])
    papers.give(saved.document_id, CredibilitySignals(doi=DOI))
    papers.give(found.document_id, CredibilitySignals(doi=DOI))
    papers.give(unread.document_id, CredibilitySignals(doi="10.1/unread"))
    kind = SourceKind.ACADEMIC
    outcome = SourceOutcome(
        source=kind, rung=0, state=CapabilityState.OK, passages=(saved, unread, found)
    )

    left = retrieval._without_retracted({kind: outcome}, papers)

    assert left[kind].passages == (replace(saved, retracted=True), unread)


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
