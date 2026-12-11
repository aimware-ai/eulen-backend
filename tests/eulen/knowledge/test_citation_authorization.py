"""`corpus.chunk_texts_readable`: what a student may *introduce* a citation to (§10.12, §32.21).

Distinct from `chunk_texts`, which resolves a citation that already exists and must keep
resolving however the source has since changed. This is the read for a new claim, so it applies
§10.3.1's licence gate and §32.21's tenant predicate — and, because a missing chunk and a
forbidden one are reported identically, it cannot be used to learn whether another student's
private document contains a phrase.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge import corpus, lifecycle, retrieval
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind

pytestmark = pytest.mark.usefixtures("database")

BODY = "The mitochondria is the powerhouse of the cell."


async def _user(session: AsyncSession) -> uuid.UUID:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user.id


async def _chunk(
    session: AsyncSession,
    *,
    owner: uuid.UUID | None = None,
    cleared: bool = True,
    kind: DocumentKind = DocumentKind.USER_UPLOAD,
) -> CorpusChunk:
    document = await corpus.add_document(
        session,
        kind=kind,
        title="A source",
        language="en",
        licence_cleared_at=datetime.now(UTC) if cleared else None,
        owner_user_id=owner,
    )
    return await corpus.add_chunk(
        session,
        document,
        body=BODY,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )


async def test_a_student_may_cite_the_corpus(session: AsyncSession) -> None:
    me = await _user(session)
    chunk = await _chunk(session, owner=None, kind=DocumentKind.BOOK)

    citable = await corpus.chunk_texts_readable(session, user_id=me, chunk_ids=(chunk.id,))

    assert (citable[chunk.id].text, citable[chunk.id].page) == (BODY, None)


async def test_a_student_may_cite_their_own_upload(session: AsyncSession) -> None:
    me = await _user(session)
    chunk = await _chunk(session, owner=me)

    citable = await corpus.chunk_texts_readable(session, user_id=me, chunk_ids=(chunk.id,))

    assert chunk.id in citable


async def test_a_student_may_not_cite_another_students_upload(session: AsyncSession) -> None:
    """Absent from the result exactly as a chunk that does not exist is — the caller cannot
    tell the two apart, so verification is not an oracle for a private document's contents."""
    me = await _user(session)
    other = await _user(session)
    theirs = await _chunk(session, owner=other)
    mine = await _chunk(session, owner=me)

    citable = await corpus.chunk_texts_readable(
        session, user_id=me, chunk_ids=(theirs.id, mine.id, uuid.uuid4())
    )

    assert set(citable) == {mine.id}


async def test_an_uncleared_document_is_never_citable(session: AsyncSession) -> None:
    """§10.3.1's gate is unconditional, and it applies to a *new* citation as much as to a
    retrieval."""
    me = await _user(session)
    chunk = await _chunk(session, owner=me, cleared=False)

    assert await corpus.chunk_texts_readable(session, user_id=me, chunk_ids=(chunk.id,)) == {}


async def test_a_superseded_chunk_stays_citable(session: AsyncSession) -> None:
    """It is text a source once contained, and a document quoting an earlier edition is
    quoting something real — the same reason `chunk_texts` keeps it resolvable."""
    me = await _user(session)
    chunk = await _chunk(session, owner=None, kind=DocumentKind.BOOK)
    await lifecycle.supersede(session, chunk.document_id)

    assert chunk.id in await corpus.chunk_texts_readable(session, user_id=me, chunk_ids=(chunk.id,))


async def test_no_ids_is_no_work(session: AsyncSession) -> None:
    me = await _user(session)

    assert await corpus.chunk_texts_readable(session, user_id=me, chunk_ids=()) == {}


async def test_evidence_read_back_is_the_passage_the_answer_had(session: AsyncSession) -> None:
    """`retrieval.recover`: in the order asked for, described as what it is (§22.4)."""
    me = await _user(session)
    book = await _chunk(session, kind=DocumentKind.BOOK)
    mine = await _chunk(session, owner=me)

    found = await retrieval.recover(
        session, user_id=me, chunk_ids=(mine.id, book.id, mine.id, uuid.uuid4())
    )

    assert [passage.chunk_id for passage in found] == [mine.id, book.id]
    assert [passage.text for passage in found] == [BODY, BODY]
    assert {passage.document_title for passage in found} == {"A source"}
    assert found[0].disclosure != found[1].disclosure
    assert found[0].token_count == mine.token_count


async def test_evidence_the_reader_may_not_cite_is_not_read_back(session: AsyncSession) -> None:
    """A member's private file does not reach a shared thread's turn, which reads as nobody, and
    a source removed from the Library does not come back to its own student."""
    me = await _user(session)
    mine = await _chunk(session, owner=me)
    uncleared = await _chunk(session, owner=me, cleared=False)
    theirs = await _chunk(session, owner=await _user(session))
    book = await _chunk(session, kind=DocumentKind.BOOK)
    every = (mine.id, uncleared.id, theirs.id, book.id)

    assert [p.chunk_id for p in await retrieval.recover(session, user_id=me, chunk_ids=every)] == [
        mine.id,
        book.id,
    ]
    assert [
        p.chunk_id for p in await retrieval.recover(session, user_id=None, chunk_ids=every)
    ] == [book.id]

    document = await session.get(CorpusDocument, mine.document_id)
    assert document is not None
    document.deleted_at = datetime.now(UTC)
    await session.flush()

    assert await retrieval.recover(session, user_id=me, chunk_ids=(mine.id,)) == ()
