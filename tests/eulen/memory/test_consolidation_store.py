"""The store's occasional review, carried out against the rows (`memory.consolidation.apply`,
`service.review_set`, `service.mark_reviewed`, §11.3)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from eulen.data.engine import Database
from eulen.memory import consolidation, service
from eulen.memory.consolidation import Retirement, RetireReason, ReviewJudgement
from eulen.memory.models import MemoryCategory, MemoryStatus, StudentContext, UserMemory
from tests.eulen.memory.test_memory import (
    _add,
    _age,
    _snapshot,
    _stored,
    _studies,
    _university,
    student,
)

__all__ = ["student"]

pytestmark = pytest.mark.usefixtures("database")

AT = datetime(2026, 12, 12, 9, tzinfo=UTC)


async def _eulens(database: Database, student: uuid.UUID, content: str) -> UserMemory:
    """A fact Eulen learned from a turn, which is the only kind a review may retire."""
    return await _add(
        database, student, content, MemoryCategory.PROFILE_FACT, learned_from=uuid.uuid4()
    )


async def _shown(database: Database, student: uuid.UUID) -> list[UserMemory]:
    async with database.session() as session:
        facts = await service.review_set(session, student)
        session.expunge_all()
    return facts


async def _review(
    database: Database,
    student: uuid.UUID,
    shown: list[UserMemory],
    *entries: Retirement,
) -> tuple[UserMemory, ...]:
    async with database.session() as session:
        return await consolidation.apply(
            session, student, ReviewJudgement(retire=list(entries)), shown=shown, at=AT
        )


def _duplicate(of: UserMemory, kept: UserMemory) -> Retirement:
    return Retirement(target_id=of.id, reason=RetireReason.DUPLICATE, kept_id=kept.id)


# ------------------------------------------------------------------ what it reads ---


async def test_the_review_reads_every_fact_that_applies_oldest_said_first(
    database: Database, student: uuid.UUID
) -> None:
    older = await _eulens(database, student, "studies statics")
    newer = await _eulens(database, student, "prefers worked examples")
    await _age(database, older.id, days=10)

    assert [fact.id for fact in await _shown(database, student)] == [older.id, newer.id]


async def test_a_fact_from_a_context_the_student_left_is_never_reviewed(
    database: Database, student: uuid.UUID
) -> None:
    """Set aside, not stale (§11.7): it applies again if they go back."""
    just = await _university(database, "JUST")
    await _add(database, student, "the library closes at ten", anchored_to=StudentContext(just))
    general = await _eulens(database, student, "studies statics")

    assert [fact.id for fact in await _shown(database, student)] == [general.id]
    await _studies(database, student, university=just)
    assert len(await _shown(database, student)) == 2


# ------------------------------------------------------------------ what it does ---


async def test_a_duplicate_and_a_lapsed_fact_are_superseded_and_the_rest_are_read(
    database: Database, student: uuid.UUID
) -> None:
    kept = await _eulens(database, student, "is writing a thesis on soil erosion")
    duplicate = await _eulens(database, student, "thesis topic: soil erosion")
    lapsed = await _eulens(database, student, "has a statics exam on 2026-12-01")
    untouched = await _eulens(database, student, "prefers worked examples")
    shown = await _shown(database, student)

    retired = await _review(
        database,
        student,
        shown,
        _duplicate(duplicate, kept),
        Retirement(target_id=lapsed.id, reason=RetireReason.LAPSED),
    )

    assert {fact.id for fact in retired} == {duplicate.id, lapsed.id}
    for gone in (duplicate, lapsed):
        stored = await _stored(database, gone.id)
        assert stored is not None, "superseded, never deleted: the audit trail stays (§11.3)"
        assert stored.status is MemoryStatus.SUPERSEDED
    for standing in (kept, untouched):
        stored = await _stored(database, standing.id)
        assert stored is not None and stored.status is MemoryStatus.ACTIVE
        assert stored.reviewed_at == AT
        assert stored.updated_at == standing.updated_at, "read is not said"


async def test_the_students_own_fact_is_never_retired_whatever_the_answer_says(
    database: Database, student: uuid.UUID
) -> None:
    theirs = await _add(database, student, "prefers worked examples")
    ours = await _eulens(database, student, "likes worked examples")
    corrected = await _eulens(database, student, "studies statics")
    async with database.session() as session:
        row = await service.locked(session, student, corrected.id)
        assert row is not None
        await service.edit(session, row, content="studies statics and dynamics")
    shown = await _shown(database, student)

    retired = await _review(
        database,
        student,
        shown,
        _duplicate(theirs, ours),
        Retirement(target_id=corrected.id, reason=RetireReason.LAPSED),
    )

    assert retired == ()
    for fact in (theirs, ours, corrected):
        stored = await _stored(database, fact.id)
        assert stored is not None and stored.status is MemoryStatus.ACTIVE


async def test_the_students_own_fact_may_be_the_one_that_stays(
    database: Database, student: uuid.UUID
) -> None:
    theirs = await _add(database, student, "prefers worked examples")
    ours = await _eulens(database, student, "likes worked examples")

    retired = await _review(
        database, student, await _shown(database, student), _duplicate(ours, theirs)
    )

    assert [fact.id for fact in retired] == [ours.id]


async def test_a_fact_changed_while_the_reviewer_read_it_is_left_and_unread(
    database: Database, student: uuid.UUID
) -> None:
    """The rows are the authority; the answer was about words that are no longer there."""
    kept = await _eulens(database, student, "works at the bookshop")
    rewritten = await _eulens(database, student, "works at a bookshop")
    shown = await _shown(database, student)
    async with database.session() as session:
        row = await service.locked(session, student, rewritten.id)
        assert row is not None
        await service.edit(session, row, content="works at the library", actor=service.ACTOR_SYSTEM)

    retired = await _review(database, student, shown, _duplicate(rewritten, kept))

    assert retired == ()
    stored = await _stored(database, rewritten.id)
    assert stored is not None
    assert stored.status is MemoryStatus.ACTIVE and stored.reviewed_at is None


async def test_an_entry_about_a_fact_it_was_not_shown_or_whose_keeper_is_gone_is_skipped(
    database: Database, student: uuid.UUID
) -> None:
    kept = await _eulens(database, student, "is writing a thesis on soil erosion")
    duplicate = await _eulens(database, student, "thesis topic: soil erosion")
    other = await _eulens(database, student, "studies statics")
    shown = await _shown(database, student)
    async with database.session() as session:
        row = await service.locked(session, student, kept.id)
        assert row is not None
        await service.supersede(session, row)

    retired = await _review(
        database,
        student,
        shown,
        _duplicate(duplicate, kept),
        Retirement(target_id=uuid.uuid4(), reason=RetireReason.LAPSED),
        Retirement(target_id=other.id, reason=RetireReason.DUPLICATE, kept_id=uuid.uuid4()),
    )

    assert retired == ()
    for standing in (duplicate, other):
        stored = await _stored(database, standing.id)
        assert stored is not None and stored.status is MemoryStatus.ACTIVE


async def test_one_students_review_cannot_reach_another_students_fact(
    database: Database, student: uuid.UUID
) -> None:
    theirs = await _eulens(database, student, "studies statics")
    shown = await _snapshot(database, theirs.id)
    stranger = uuid.uuid4()

    async with database.session() as session:
        retired = await consolidation.apply(
            session,
            stranger,
            ReviewJudgement(retire=[Retirement(target_id=theirs.id, reason=RetireReason.LAPSED)]),
            shown=[shown],
            at=AT,
        )

    assert retired == ()
    stored = await _stored(database, theirs.id)
    assert stored is not None
    assert stored.status is MemoryStatus.ACTIVE and stored.reviewed_at is None


async def test_new_words_are_unread_again(database: Database, student: uuid.UUID) -> None:
    fact = await _eulens(database, student, "works at the bookshop")
    await _review(database, student, await _shown(database, student))
    async with database.session() as session:
        row = await service.locked(session, student, fact.id)
        assert row is not None
        assert row.reviewed_at == AT
        await service.edit(session, row, content="works at the library")

    stored = await _stored(database, fact.id)
    assert stored is not None and stored.reviewed_at is None
