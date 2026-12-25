"""What the personal-material rung reads, and what a §10.6 scope resolves to (§10.6, §16.1,
§32.21).

**The regression this file exists for.** A Library holds four kinds of entry, and two of them
were unreachable: an imported reference is a `paper` document (which the rung did not read at
all), and a bookmark points at a document the student did not create (which no rung reached once
an object scope had excluded the other). Scoping a turn to either returned nothing while the UI
offered it.

**Which rung answers is not the student's side of it.** An object scope names documents, and the
rung that holds the named document is the one that answers — the personal-material rung for an
upload, an imported reference or a saved page; the book library for a book — while the rungs that
hold none of them step aside with `scope_excluded`. No document is served by two rungs.

**And the boundary that must not move.** The `paper` kind is also how an *externally retrieved*
work is stored, so a rung that read every `paper` document would hand a student someone else's
fetched paper and call it their own material. Ownership is what separates the two, and these
tests pin both directions.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge import corpus, library
from eulen.knowledge.models import CapabilityState, DocumentKind, NotCheckedReason
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.scope import Scope, ScopeKind, unavailable_scope_ids
from eulen.knowledge.sources import SourceRequest
from eulen.workspace.models import LibraryItem, LibraryItemKind
from tests.conftest import catalogue_course

pytestmark = pytest.mark.usefixtures("database")

PASSAGE = "Mitosis separates the chromosomes in a cell nucleus into two identical sets."


def _rung(database: Database, *, owned: bool = False) -> Any:
    factory = library.personal_material if owned else library.book_library
    return factory(
        database=database,
        reranker=NoReranker(),
        embedding_model=None,
        english_configuration="english",
        arabic_configuration="arabic",
        candidate_limit=50,
        relevance_floor=0.0,
        metering=None,
    )


def _request(**overrides: Any) -> SourceRequest:
    base: dict[str, Any] = {
        "query": "how does mitosis separate chromosomes",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
    }
    base.update(overrides)
    return SourceRequest(**base)


async def _document(
    session: AsyncSession,
    *,
    kind: DocumentKind,
    body: str = PASSAGE,
    owner: uuid.UUID | None = None,
    title: str = "A document",
) -> uuid.UUID:
    document = await corpus.add_document(
        session,
        kind=kind,
        title=title,
        language="en",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=owner,
    )
    await corpus.add_chunk(
        session,
        document,
        body=body,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    return document.id


async def _user(session: AsyncSession) -> uuid.UUID:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user.id


# -------------------------------------------------------- the student's own material ---


async def test_an_imported_reference_is_retrievable_as_the_students_own_material(
    database: Database,
) -> None:
    """An imported record is a `paper` document the student owns, and §16.1 puts it in their
    Library — so the rung must read it, or the import is a dead end for retrieval."""
    async with database.session() as session:
        owner = await _user(session)
        await _document(session, kind=DocumentKind.PAPER, owner=owner, title="Imported paper")

    outcome = await _rung(database, owned=True).search(_request(user_id=owner))

    assert outcome.state is CapabilityState.OK
    assert outcome.passages[0].document_title == "Imported paper"


async def test_an_owned_upload_and_an_owned_import_are_both_read(database: Database) -> None:
    async with database.session() as session:
        owner = await _user(session)
        await _document(session, kind=DocumentKind.USER_UPLOAD, owner=owner, title="My notes")
        await _document(session, kind=DocumentKind.PAPER, owner=owner, title="Imported paper")

    outcome = await _rung(database, owned=True).search(_request(user_id=owner))

    assert {passage.document_title for passage in outcome.passages} == {
        "My notes",
        "Imported paper",
    }


async def test_an_externally_retrieved_paper_is_not_the_students_own_material(
    database: Database,
) -> None:
    """The other direction, and the reason ownership is required: an unowned `paper` is a work
    the academic rung fetched into the shared corpus, and returning it here would describe
    someone else's work as the student's own."""
    async with database.session() as session:
        owner = await _user(session)
        await _document(session, kind=DocumentKind.PAPER, owner=None, title="Fetched paper")

    outcome = await _rung(database, owned=True).search(_request(user_id=owner))

    assert outcome.passages == ()


# ------------------------------------------------------------ §10.6's explicit scope ---


async def test_a_scoped_turn_reaches_a_bookmarked_book_through_the_book_library(
    database: Database,
) -> None:
    """A bookmark points at a document the student did not create, so a turn scoped to it is the
    one way to retrieve it. *Which* rung answers is a separate question, and no document is
    served by two: a book is the book library's (§10.3), so the rung that holds it answers, and
    the personal-material rung steps aside with `scope_excluded` rather than reporting `empty`
    about a document it never searched."""
    async with database.session() as session:
        owner = await _user(session)
        bookmarked = await _document(session, kind=DocumentKind.BOOK, owner=None, title="A book")
    scope = Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(bookmarked,))

    outcome = await _rung(database).search(_request(user_id=owner, scope=scope))
    personal = await _rung(database, owned=True).search(_request(user_id=owner, scope=scope))

    assert outcome.state is CapabilityState.OK
    assert outcome.passages[0].document_title == "A book"
    assert outcome.passages[0].disclosure == "course material"
    assert personal.passages == ()
    assert personal.state is CapabilityState.NOT_CHECKED
    assert personal.not_checked_reason is NotCheckedReason.SCOPE_EXCLUDED


async def test_a_scoped_turn_reaches_a_bookmarked_web_page_with_its_own_disclosure(
    database: Database,
) -> None:
    """Disclosure follows the *document*, not the rung: a cached page is never described as
    the student's own material."""
    async with database.session() as session:
        owner = await _user(session)
        page = await _document(session, kind=DocumentKind.WEB, owner=None, title="A page")

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner, scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(page,)))
    )

    assert outcome.state is CapabilityState.OK
    assert outcome.passages[0].disclosure == "a general web page, not an academic source"


async def test_a_scope_naming_another_students_document_steps_the_rung_aside(
    database: Database,
) -> None:
    """An explicit scope is not an authorization: the tenant predicate still applies.

    Two layers hold the same line. At submission, `unavailable_scope_ids` reports the
    entry as unusable — one answer for "does not exist", "is someone else's", "was removed" and
    "is not cleared", so a student cannot probe which identifiers belong to someone else
    (`c6b0666`). At retrieval, a rung that holds none of what was named steps aside —
    `scope_excluded` — rather than reporting `empty` about material it was never allowed to
    search (`CorpusSource._holds_any`).
    """
    async with database.session() as session:
        owner = await _user(session)
        other = await _user(session)
        theirs = await _document(
            session, kind=DocumentKind.USER_UPLOAD, owner=other, title="Theirs"
        )
        scope = Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(theirs,))
        refused = await unavailable_scope_ids(session, scope, user_id=owner)

    outcome = await _rung(database, owned=True).search(_request(user_id=owner, scope=scope))

    assert refused == (theirs,)
    assert outcome.passages == ()
    # The rung holds none of what was named, so it steps aside with the same `scope_excluded` a
    # book gets from this rung: the answer says nothing about whether the document exists, and
    # nothing about whose it is.
    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.SCOPE_EXCLUDED


async def test_a_scope_narrowing_to_a_document_with_no_match_is_empty_not_absent(
    database: Database,
) -> None:
    """The turn named the documents, so "the corpus has material but none of it is about this"
    would be a statement about documents the turn excluded."""
    async with database.session() as session:
        owner = await _user(session)
        picked = await _document(
            session, kind=DocumentKind.PAPER, owner=owner, body="Ohm's law relates voltage."
        )

    outcome = await _rung(database, owned=True).search(
        _request(
            user_id=owner,
            scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(picked,)),
            query="photosynthesis chloroplast thylakoid",
        )
    )

    assert outcome.state is CapabilityState.EMPTY


async def test_the_book_library_rung_is_still_excluded_by_an_object_scope(
    database: Database,
) -> None:
    """Unchanged by §16.1's fix: the two internal rungs keep their own remits, and the personal
    one is what a Library item resolves to."""
    async with database.session() as session:
        await _document(session, kind=DocumentKind.BOOK, owner=None)

    outcome = await _rung(database).search(
        _request(scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(uuid.uuid4(),)))
    )

    assert outcome.state is CapabilityState.NOT_CHECKED


# ---------------------------------------------------------------- a course's turn ---


async def _filed(
    session: AsyncSession, owner: uuid.UUID, courses: list[uuid.UUID], title: str
) -> None:
    """An upload, and its Library item filed under `courses` (the item has its document's id)."""
    document = await _document(session, kind=DocumentKind.USER_UPLOAD, owner=owner, title=title)
    session.add(
        LibraryItem(
            id=document, user_id=owner, kind=LibraryItemKind.UPLOAD, title=title, course_ids=courses
        )
    )
    await session.flush()


async def test_a_course_turn_reads_only_the_students_files_filed_under_it(
    database: Database,
) -> None:
    course = await catalogue_course(database)
    async with database.session() as session:
        owner = await _user(session)
        await _filed(session, owner, [course], "Filed notes")
        await _filed(session, owner, [uuid.uuid4(), course], "Shared notes")
        await _filed(session, owner, [], "Loose notes")

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner, scope=Scope(kind=ScopeKind.COURSE, ids=(course,)))
    )

    assert outcome.state is CapabilityState.OK
    assert {passage.document_title for passage in outcome.passages} == {
        "Filed notes",
        "Shared notes",
    }


async def test_a_course_with_nothing_filed_is_empty_for_the_students_own_rung(
    database: Database,
) -> None:
    course = await catalogue_course(database)
    async with database.session() as session:
        owner = await _user(session)
        await _filed(session, owner, [], "Loose notes")

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner, scope=Scope(kind=ScopeKind.COURSE, ids=(course,)))
    )

    assert outcome.state is CapabilityState.EMPTY
    assert outcome.passages == ()


async def test_a_course_turn_leaves_the_book_library_in_reach(database: Database) -> None:
    """A course is what the conversation is about, not a list of sources: the books are still
    read, ranked for the course's university by the turn's silo."""
    course = await catalogue_course(database)
    async with database.session() as session:
        await _document(session, kind=DocumentKind.BOOK, owner=None, title="A textbook")

    outcome = await _rung(database).search(
        _request(scope=Scope(kind=ScopeKind.COURSE, ids=(course,)))
    )

    assert outcome.state is CapabilityState.OK
    assert outcome.passages[0].document_title == "A textbook"


async def test_a_course_the_catalogue_does_not_hold_is_unavailable(database: Database) -> None:
    course = await catalogue_course(database)
    unknown = uuid.uuid4()
    async with database.session() as session:
        owner = await _user(session)
        held = await unavailable_scope_ids(
            session, Scope(kind=ScopeKind.COURSE, ids=(course,)), user_id=owner
        )
        missing = await unavailable_scope_ids(
            session, Scope(kind=ScopeKind.COURSE, ids=(unknown,)), user_id=owner
        )

    assert (held, missing) == ((), (unknown,))
