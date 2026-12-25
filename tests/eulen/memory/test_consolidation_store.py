"""The store's occasional review, carried out against the rows (`memory.consolidation.apply`,
`service.review_set`, `service.mark_reviewed`, §11.3)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest

from eulen.accounts.ledger import lock_account
from eulen.data.engine import Database
from eulen.memory import consolidation, lifecycle, service
from eulen.memory.consolidation import Retirement, RetireReason, ReviewJudgement
from eulen.memory.models import MemoryCategory, MemoryStatus, StudentContext, UserMemory
from tests.conftest import until_waiting_on_a_lock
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


async def test_a_kept_fact_reworded_while_the_reviewer_read_it_retires_nothing(
    database: Database, student: uuid.UUID
) -> None:
    """What the reviewer called the same is no longer what the kept fact says."""
    kept = await _eulens(database, student, "works at the bookshop")
    duplicate = await _eulens(database, student, "works at a bookshop")
    shown = await _shown(database, student)
    async with database.session() as session:
        row = await service.locked(session, student, kept.id)
        assert row is not None
        await service.edit(session, row, content="works at the bookshop on Fridays only")

    assert await _review(database, student, shown, _duplicate(duplicate, kept)) == ()
    stored = await _stored(database, duplicate.id)
    assert stored is not None and stored.status is MemoryStatus.ACTIVE


async def test_a_duplicate_is_kept_where_the_other_fact_reaches_fewer_answers(
    database: Database, student: uuid.UUID
) -> None:
    """The reviewer reads words alone. A fact every answer follows (§11.5) is not given up for one
    that has to rank, nor one true anywhere for one a move sets aside (§11.7), nor one a turn may
    use for one it may not (§8.5). A contradicted fact is wrong however far it reached."""
    just = await _university(database, "JUST")
    await _studies(database, student, university=just)
    anywhere = await _eulens(database, student, "prefers explanations in Arabic")
    here = await _add(
        database,
        student,
        "wants Arabic explanations",
        anchored_to=StudentContext(just),
        learned_from=uuid.uuid4(),
    )
    ranked = await _eulens(database, student, "likes short paragraphs")
    always = await _eulens(database, student, "wants every answer in short paragraphs")
    async with database.session() as session:
        row = await service.locked(session, student, always.id)
        assert row is not None
        await service.edit(session, row, standing=True, actor=service.ACTOR_SYSTEM)
    used = await _eulens(database, student, "takes a tablet for migraine")
    withheld = await _add(
        database,
        student,
        "takes migraine tablets",
        MemoryCategory.SAFETY_SENSITIVE,
        learned_from=uuid.uuid4(),
    )
    shown = await _shown(database, student)

    kept = await _review(
        database,
        student,
        shown,
        _duplicate(anywhere, here),
        _duplicate(always, ranked),
        _duplicate(used, withheld),
    )
    retired = await _review(
        database,
        student,
        shown,
        _duplicate(here, anywhere),
        Retirement(target_id=always.id, reason=RetireReason.OUTDATED, kept_id=ranked.id),
        _duplicate(withheld, used),
    )

    assert kept == ()
    assert [fact.id for fact in retired] == [here.id, always.id, withheld.id]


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


async def test_an_answer_to_a_message_waits_for_a_review_before_it_holds_a_fact(
    database: Database, student: uuid.UUID
) -> None:
    """A review holds the student's lock and then takes the facts it retires. An answer that
    revises one of them and adds another needs both as well: were it to take the fact first, each
    would wait for the other."""
    lapsed = await _eulens(database, student, "has a statics exam on 2026-12-01")
    shown = await _shown(database, student)
    answer = lifecycle.MemoryJudgements(
        operations=[
            lifecycle.MemoryJudgement(action=lifecycle.MemoryAction.DELETE, target_id=lapsed.id),
            lifecycle.MemoryJudgement(action=lifecycle.MemoryAction.ADD, content="passed statics"),
        ]
    )

    async def judge() -> tuple[lifecycle.Outcome, ...]:
        async with database.session() as session:
            return await lifecycle.apply_all(
                session,
                student,
                answer,
                source_turn_id=uuid.uuid4(),
                existing=shown,
                context=StudentContext(),
            )

    async with database.session() as reviewing:
        await lock_account(reviewing, student)
        judging = asyncio.create_task(judge())
        await until_waiting_on_a_lock(database)
        retired = await consolidation.apply(
            reviewing,
            student,
            ReviewJudgement(retire=[Retirement(target_id=lapsed.id, reason=RetireReason.LAPSED)]),
            shown=shown,
            at=AT,
        )

    assert [fact.id for fact in retired] == [lapsed.id]
    assert lifecycle.summary(await judging) == "add"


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
