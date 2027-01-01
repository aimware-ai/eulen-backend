"""An uploaded PDF that is a retracted paper is treated as a saved one is, and nobody outside is
asked (§32.167)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import httpx2
import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.events.outbox import OutboundEvent
from eulen.data.engine import Database
from eulen.knowledge import corpus, lifecycle, retraction
from eulen.knowledge.external import candidate_ranking, jobs
from eulen.knowledge.external.credibility import (
    NO_RECORD,
    CredibilitySignals,
    CredibilityStore,
    FlaggedWork,
)
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.knowledge.passages import Passage
from eulen.workspace import library
from eulen.workspace.models import LibraryItem, LibraryItemKind
from tests.eulen.knowledge.external.test_jobs import sweep
from tests.eulen.knowledge.external.test_retracted_notice import _kept, _named, _student

DOI = "10.1016/j.uploaded.2020.01"
TITLE = "Mitosis and the Separation of Chromosomes in Cultured Human Cells"
PAPER = (
    f"Cell Reports\n\n{TITLE}\n\nA. Author 1 , B. Author 2",
    "Mitosis separates the chromosomes of a cell before the cell divides in two. " * 10,
)
NOW = datetime(2027, 1, 1, tzinfo=UTC)


async def _upload(
    database: Database,
    owner: uuid.UUID,
    *pages: str,
    stated: tuple[str, ...] = (DOI,),
    library_item: bool = True,
) -> uuid.UUID:
    """A PDF as ingestion leaves it: a page a chunk, and the DOIs its opening pages print."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="scan-final-2.pdf",
            language="en",
            licence_cleared_at=NOW,
            owner_user_id=owner,
            stated_dois=stated,
        )
        for number, body in enumerate(pages or PAPER, start=1):
            await corpus.add_chunk(
                session,
                document,
                body=body,
                order_index=number,
                page=number,
                bbox={"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9},
                english_configuration="english",
                arabic_configuration="arabic",
            )
        if library_item:
            session.add(
                LibraryItem(
                    id=document.id,
                    user_id=owner,
                    kind=LibraryItemKind.UPLOAD,
                    title="scan-final-2.pdf",
                )
            )
        return document.id


async def _retracted(database: Database, doi: str = DOI, title: str | None = TITLE) -> uuid.UUID:
    store = CredibilityStore()
    async with database.session() as session:
        await store.set_retracted(session, [doi], now=NOW)
        if title is not None:
            await store.entitle(session, {doi: title})
        found = await session.scalar(select(SourceRecord.id).where(SourceRecord.doi == doi))
        assert found is not None
        return found


async def _known(database: Database, *ids: uuid.UUID) -> set[uuid.UUID]:
    async with database.session() as session:
        return await retraction.retracted(session, ids)


async def test_a_retraction_learnt_after_the_upload_shows_and_a_withdrawn_one_stops(
    database: Database,
) -> None:
    owner = await _student(database)
    item = await _upload(database, owner)
    attachment = await _upload(database, owner, library_item=False)
    kept = await _kept(database, owner, item)
    assert await _known(database, item, attachment, kept) == set()

    record = await _retracted(database, title=f"RETRACTED: {TITLE}")
    assert await _known(database, item, attachment, kept) == {item, attachment, kept}

    async with database.session() as session:
        flagged = FlaggedWork(id=record, doi=DOI, openalex=None)
        await CredibilityStore().settle_retractions(session, [flagged], {record}, now=NOW)
    assert await _known(database, item, attachment, kept) == set()
    async with database.session() as session:
        # A title is kept of retracted works alone.
        assert await session.scalar(select(SourceRecord.title)) is None


async def test_an_upload_is_still_used_and_says_that_it_was_retracted(database: Database) -> None:
    owner = await _student(database)
    item = await _upload(database, owner)
    await _retracted(database)

    outcome = await _named(database, owner, item)

    assert outcome.passages
    assert all(passage.retracted for passage in outcome.passages)
    assert await retraction.withdrawn(database, [item], user_id=owner) == set()
    async with database.session() as session:
        saved = await session.get_one(LibraryItem, item)
        assert (await library.details(session, [saved]))[item].source_retracted


@pytest.mark.parametrize(
    ("pages", "stated", "title"),
    [
        pytest.param((f"Comment on\n\n{TITLE}", PAPER[1]), (DOI,), TITLE, id="a comment"),
        pytest.param((PAPER[0], "A list"), (DOI,), TITLE, id="a reading list"),
        pytest.param(PAPER, ("10.1016/j.own", DOI), TITLE, id="another work's DOI beside it"),
        pytest.param(("A cover sheet", PAPER[1], TITLE), (DOI,), TITLE, id="a title further in"),
        pytest.param(PAPER, (DOI,), None, id="a title nobody has asked for"),
        pytest.param(PAPER, (DOI,), "", id="a work with no title"),
        pytest.param(PAPER, (DOI,), "Retraction", id="a title that says nothing"),
        pytest.param(PAPER, ("10.1016/j.another",), TITLE, id="another DOI"),
        pytest.param(PAPER, (), TITLE, id="no DOI"),
    ],
)
async def test_nothing_is_said_of_a_file_that_may_not_be_the_paper(
    database: Database, pages: tuple[str, ...], stated: tuple[str, ...], title: str | None
) -> None:
    item = await _upload(database, await _student(database), *pages, stated=stated)
    await _retracted(database, title=title)

    assert await _known(database, item) == set()


async def test_the_right_one_of_several_dois_and_files_is_told(database: Database) -> None:
    """By any reading of its DOI, one being the beginning of the next."""
    owner = await _student(database)
    paper = await _upload(database, owner, stated=(f"{DOI}/full", DOI))
    other = await _upload(database, owner, stated=(f"{DOI}/full",))
    await _retracted(database)
    await _retracted(database, f"{DOI}/full", "A Retracted Work That Has a Longer DOI")

    assert await _known(database, paper, other) == {paper}


async def test_a_page_is_read_as_the_file_has_it_and_no_further_than_asked(
    database: Database,
) -> None:
    item = await _upload(database, await _student(database), "one " * 9_000, "two", "three")
    empty = await _upload(database, await _student(database), "x")
    async with database.session() as session:
        await lifecycle.supersede(session, empty)
        document = await session.get_one(CorpusDocument, item)
        await corpus.add_chunk(
            session,
            document,
            body="two and a half",
            order_index=9,
            page=2,
            bbox={"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9},
            english_configuration="english",
            arabic_configuration="arabic",
            carried=3,
        )
        read = await corpus.opening_pages(session, [item, empty], pages=2, characters=1_000)
    assert [*read] == [item]
    first, second = read[item]
    assert first == ("\n\n" + "one " * 9_000)[:1_000]
    assert second == "\n\ntwo and a half"


async def test_a_file_that_was_read_again_is_judged_by_what_it_says_now(
    database: Database,
) -> None:
    item = await _upload(database, await _student(database))
    await _retracted(database)
    async with database.session() as session:
        await lifecycle.supersede(session, item)

    assert await _known(database, item) == set()


async def test_a_page_of_uploads_costs_one_more_read_and_two_where_one_is_flagged(
    database: Database,
) -> None:
    owner = await _student(database)
    plain = [await _upload(database, owner, stated=()) for _ in range(3)]
    stating = [await _upload(database, owner, stated=(f"10.1/{n}",)) for n in range(3)]

    async def reads(ids: list[uuid.UUID]) -> int:
        statements: list[object] = []
        async with database.session() as session:
            event.listen(
                session.sync_session, "do_orm_execute", lambda state: statements.append(state)
            )
            await retraction.retracted(session, ids)
        return len(statements)

    assert await reads(plain) == 1
    assert await reads(plain + stating) == 2
    await _retracted(database, "10.1/0")
    await _retracted(database, "10.1/1")
    assert await reads(plain + stating) == 3


async def test_nothing_of_a_students_file_leaves_eulen_or_is_written_anywhere_else(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Every read that could say it, and the sweep that learns the titles, with files that state a
    DOI nobody knows and one that is retracted and has no title yet."""
    unknown, waiting = "10.1016/j.private.unknown", "10.9999/j.private.waiting"
    others = [f"10.5555/{number}" for number in range(3)]
    owner = await _student(database)
    uploads = [await _upload(database, owner, stated=(doi,)) for doi in (unknown, waiting)]
    for doi in (waiting, *others):
        await _retracted(database, doi, None)

    asked: list[str] = []

    def outside(request: httpx2.Request) -> httpx2.Response:
        asked.append(str(request.url))
        return httpx2.Response(200, json={"message": {"items": []}})

    async def refused(*_: object, **__: object) -> Any:
        raise AssertionError("a student's file must ask nobody")

    caplog.set_level(logging.DEBUG)
    with monkeypatch.context() as patched:
        patched.setattr(httpx2.AsyncClient, "send", refused)
        patched.setattr(candidate_ranking, "look_up", refused)
        async with database.session() as session:
            assert await retraction.known(session, uploads) == set()
            items = [await session.get_one(LibraryItem, each) for each in uploads]
            await library.details(session, items)
        await retraction.noted(
            database,
            [
                Passage(
                    chunk_id=uuid.uuid4(),
                    document_id=each,
                    document_title="scan-final-2.pdf",
                    text=PAPER[1],
                    disclosure="the student's own material",
                    score=1.0,
                )
                for each in uploads
            ],
        )
    crossref = CrossrefProvider(
        httpx2.AsyncClient(transport=httpx2.MockTransport(outside)), contact_email=None
    )
    monkeypatch.setattr(jobs, "TITLES_AT_ONCE", 2)
    await jobs.refresh_retractions(sweep(database, crossref))

    # By DOI, whatever students have uploaded: a retracted work is asked about because it is one.
    titles = [unquote(url) for url in asked if "select=DOI%2Ctitle" in url]
    assert [[doi for doi in (*others, waiting) if doi in url] for url in titles] == [
        others[:2],
        [others[2], waiting],
    ]
    told = [
        *asked,
        *(str(vars(record)) for record in caplog.records if record.name.startswith("eulen")),
    ]
    assert not [line for line in told if "private.unknown" in line or TITLE in line]
    async with database.session() as session:
        held = (await session.scalars(select(SourceRecord.doi))).all()
        assert sorted(filter(None, held)) == sorted((waiting, *others))
        assert await session.scalar(select(func.count()).select_from(OutboundEvent)) == 0


async def test_a_title_is_asked_for_once_and_only_of_a_retracted_work(
    session: AsyncSession,
) -> None:
    """A record without a title is stored as empty and not asked for again; no record, only when
    the caller asks `again`."""
    store = CredibilityStore()
    await store.set_retracted(session, ["10.1/a", "10.1/b", "10.1/c"], now=NOW)
    await store.record(session, [CredibilitySignals(doi="10.1/sound")], now=NOW)
    assert await store.untitled(session, after="", limit=2, again=False) == ["10.1/a", "10.1/b"]
    assert await store.untitled(session, after="10.1/b", limit=2, again=False) == ["10.1/c"]

    await store.entitle(session, {"10.1/a": "A title", "10.1/b": "", "10.1/sound": "No"})

    assert await store.untitled(session, after="", limit=9, again=True) == ["10.1/c"]
    held = await session.execute(select(SourceRecord.doi, SourceRecord.title))
    assert dict(held.tuples().all()) == {
        "10.1/a": "A title",
        "10.1/b": "",
        "10.1/c": None,
        "10.1/sound": None,
    }
    # Neither a title nor the lack of one is when the flag was last confirmed.
    await session.execute(update(SourceRecord).values(fetched_at=NOW - timedelta(days=9)))
    await store.entitle(session, {"10.1/c": NO_RECORD})
    assert await store.untitled(session, after="", limit=9, again=False) == []
    assert await store.untitled(session, after="", limit=9, again=True) == ["10.1/c"]
    assert await session.scalar(select(func.max(SourceRecord.fetched_at))) == NOW - timedelta(
        days=9
    )
