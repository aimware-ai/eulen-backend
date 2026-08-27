"""§29.2's non-optional licence-gate test, against real Postgres (§10.3.1, §4.3.2, §29.3).

**An uncleared corpus document can never be returned to a student.** §4.3.2's standing
sourcing principle — Eulen will not retrieve or use any textbook for commercial purposes
unless it has been legally cleared — is enforced in the schema and the query rather than by
process discipline, and this is the assertion that keeps that true.

Against the **real query** rather than a double, deliberately. `ranking.eligible` takes no
parameter that could turn the gate off, so the only way to prove the gate applies is to run
the query that would return the row if it did not. A unit test over a stubbed repository
would prove that the stub filters.

The rest of this module covers the tenant filter beside it (§32.21), which fails the same
way: silently, and only for the student whose material leaked.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.knowledge import corpus, ranking
from eulen.knowledge.models import DocumentKind

CLEARED_TEXT = "Photosynthesis converts light energy into chemical energy in chloroplasts."
UNCLEARED_TEXT = "Photosynthesis is described here in a textbook nobody has cleared."


async def _student(session: AsyncSession, email: str) -> User:
    user = User(email=email)
    session.add(user)
    await session.flush()
    return user


async def _write(
    session: AsyncSession,
    *,
    kind: DocumentKind,
    body: str,
    cleared: bool,
    owner: uuid.UUID | None = None,
) -> uuid.UUID:
    document = await corpus.add_document(
        session,
        kind=kind,
        title="A textbook",
        language="en",
        licence_cleared_at=datetime.now(UTC) if cleared else None,
        owner_user_id=owner,
    )
    chunk = await corpus.add_chunk(
        session,
        document,
        body=body,
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    return chunk.id


async def _search(
    session: AsyncSession, *, kind: DocumentKind, user_id: uuid.UUID | None = None
) -> set[uuid.UUID]:
    found = await ranking.lexical_arm(
        session,
        query="photosynthesis chloroplasts energy",
        configuration="english",
        kinds=(kind,),
        user_id=user_id,
        document_ids=None,
        limit=50,
    )
    return {candidate.chunk_id for candidate in found}


async def test_an_uncleared_document_can_never_be_returned(session: AsyncSession) -> None:
    """§29.2's named test, and §4.3.2's principle made mechanical."""
    cleared = await _write(session, kind=DocumentKind.BOOK, body=CLEARED_TEXT, cleared=True)
    uncleared = await _write(session, kind=DocumentKind.BOOK, body=UNCLEARED_TEXT, cleared=False)

    returned = await _search(session, kind=DocumentKind.BOOK)

    assert cleared in returned
    assert uncleared not in returned


async def test_an_uncleared_document_is_still_indexed(session: AsyncSession) -> None:
    """§10.3.1 is precise about this: an uncleared document "can be ingested and indexed
    for internal evaluation" and can never be *returned*. A pipeline that refused to store
    it would make clearance a precondition of ingestion, which is not what the principle
    says and would stall the scanning operation behind a legal queue."""
    from sqlalchemy import func, select

    from eulen.knowledge.models import CorpusChunk

    await _write(session, kind=DocumentKind.BOOK, body=UNCLEARED_TEXT, cleared=False)

    stored = await session.scalar(select(func.count()).select_from(CorpusChunk))
    assert stored == 1


async def test_clearing_a_document_makes_it_returnable(session: AsyncSession) -> None:
    """The gate is a flag rather than a deletion, so clearance is a column write and the
    corpus is usable the moment it lands — not after a re-ingestion."""
    from eulen.knowledge.models import CorpusChunk, CorpusDocument

    chunk_id = await _write(session, kind=DocumentKind.BOOK, body=CLEARED_TEXT, cleared=False)
    assert chunk_id not in await _search(session, kind=DocumentKind.BOOK)

    chunk = await session.get(CorpusChunk, chunk_id)
    assert chunk is not None
    document = await session.get(CorpusDocument, chunk.document_id)
    assert document is not None
    document.licence_cleared_at = datetime.now(UTC)
    await session.flush()

    assert chunk_id in await _search(session, kind=DocumentKind.BOOK)


# ------------------------------------------------------------------ tenant filter ---


async def test_one_students_upload_is_not_returned_to_another(session: AsyncSession) -> None:
    """§32.21 puts every tenant filter in application code, which means the filter has to
    be *in the query* — and a `user_upload` document with no owner predicate would return
    every student's uploads to every student."""
    owner = await _student(session, "owner@example.edu.jo")
    intruder = await _student(session, "intruder@example.edu.jo")
    chunk_id = await _write(
        session,
        kind=DocumentKind.USER_UPLOAD,
        body=CLEARED_TEXT,
        cleared=True,
        owner=owner.id,
    )

    assert chunk_id in await _search(session, kind=DocumentKind.USER_UPLOAD, user_id=owner.id)
    assert chunk_id not in await _search(
        session, kind=DocumentKind.USER_UPLOAD, user_id=intruder.id
    )


async def test_an_absent_principal_narrows_rather_than_widens(session: AsyncSession) -> None:
    """The safe direction. A missing `user_id` restricts to ownerless documents rather than
    returning everyone's — the opposite default would make a lost principal a data leak."""
    owner = await _student(session, "owner2@example.edu.jo")
    chunk_id = await _write(
        session,
        kind=DocumentKind.USER_UPLOAD,
        body=CLEARED_TEXT,
        cleared=True,
        owner=owner.id,
    )

    assert chunk_id not in await _search(session, kind=DocumentKind.USER_UPLOAD, user_id=None)


async def test_a_rung_only_sees_its_own_document_kinds(session: AsyncSession) -> None:
    """The two internal rungs read one table and differ in exactly two predicates; a kind
    filter that leaked would make the book library answer from a student's own uploads."""
    owner = await _student(session, "owner3@example.edu.jo")
    upload = await _write(
        session,
        kind=DocumentKind.USER_UPLOAD,
        body=CLEARED_TEXT,
        cleared=True,
        owner=owner.id,
    )

    assert upload not in await _search(session, kind=DocumentKind.BOOK, user_id=owner.id)
