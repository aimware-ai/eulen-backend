"""What the personal-material rung reads, and what a §10.6 scope resolves to (§10.6, §16.1,
§32.21).

**The regression this file exists for.** A Library holds four kinds of entry, and two of them
were unreachable: an imported reference is a `paper` document (which the rung did not read at
all), and a bookmark points at a document the student did not create (which the rung could not
reach once a scope excluded the book library). Scoping a turn to either returned nothing while
the UI offered it.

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
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.sources import SourceRequest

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


async def test_a_bookmarked_book_is_the_book_library_rungs_and_not_the_personal_ones(
    database: Database,
) -> None:
    """A scope resolves to whichever rung holds the document, and a book is rung 1's.

    **The negative half of the arbitration, which is what keeps it single-owner.** No document
    is served by two rungs (`library.SAVED_KINDS` records why `BOOK` is not among the personal
    rung's kinds), so the personal rung steps aside here — `scope_excluded`, which is a step
    aside rather than a failure — and the book-library rung is the one that reaches the
    bookmark (`test_library.py`, §10.1.1). Both directions are asserted because the positive
    one alone would still hold if both rungs served it, and then one retrieved passage would
    be two.
    """
    async with database.session() as session:
        owner = await _user(session)
        bookmarked = await _document(session, kind=DocumentKind.BOOK, owner=None, title="A book")

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner, scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(bookmarked,)))
    )

    assert outcome.passages == ()
    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.SCOPE_EXCLUDED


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


async def test_a_scope_naming_another_students_document_returns_nothing(
    database: Database,
) -> None:
    """An explicit scope is not an authorization: the rung holds only what it may serve.

    The tenant predicate is part of what "holds" means (`library._holds_any`), so the rung
    steps aside `scope_excluded` rather than searching and reporting `empty` — and
    `scope_excluded` is the honest of the two, because the turn named something this rung
    does not hold. Nothing reaches the student either way: the submission path refuses such a
    scope outright before retrieval runs (`422 scope_unavailable`, one answer whether the item
    does not exist, is deleted, is another student's, or is not cleared for use), so what this
    pins is the rung's own boundary rather than a route's.
    """
    async with database.session() as session:
        owner = await _user(session)
        other = await _user(session)
        theirs = await _document(
            session, kind=DocumentKind.USER_UPLOAD, owner=other, title="Theirs"
        )

    outcome = await _rung(database, owned=True).search(
        _request(user_id=owner, scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(theirs,)))
    )

    assert outcome.passages == ()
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
