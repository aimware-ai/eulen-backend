"""§11.5's per-user ceiling: one bound, enforced at the write, honoured by every writer (§32.77).

The ceiling used to be a check in the extraction judge's path, tested against a list capped at
twenty, and the memory panel wrote past it without knowing it existed. What is asserted here is
the rule that replaced that, from the four directions it can fail:

- **Who is refused and who makes room.** A student's own entry is refused at the ceiling and
  never paid for by giving up another fact; Eulen's inference makes room, but only from facts
  the system wrote and the student never touched, and learns nothing when there are none.
- **What counts.** Every stored active fact, applied or set aside (§11.7); not a superseded
  one; and a student who deletes a fact has made room, with no allowance carried forward.
- **Whether it holds under concurrency.** The count and the insert are one decision per
  student, so no interleaving of panel writes and judge writes overshoots.
- **Whether it can be bypassed.** Nothing but `service.add` constructs a memory row, held as a
  property of the source tree rather than as a promise about the callers we know of.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from eulen.accounts.models import Major, University, User
from eulen.data.engine import Database
from eulen.memory import lifecycle, service
from eulen.memory.models import (
    MAX_FACT_LENGTH,
    MemoryCategory,
    MemoryStatus,
    StudentContext,
    UserMemory,
)
from eulen.memory.router import MemoryCreate, MemoryPatch
from tests.conftest import REPOSITORY_ROOT, until_waiting_on_a_lock

pytestmark = pytest.mark.usefixtures("database")

CEILING = 3
"""A ceiling small enough to fill in a test. The real one is 200; nothing here depends on the
number, and `test_the_real_ceiling_is_two_hundred` pins that separately."""


@pytest.fixture
def small_ceiling(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(service, "PER_USER_CEILING", CEILING)
    return CEILING


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _write(
    database: Database,
    student: uuid.UUID,
    content: str,
    *,
    learned_from: uuid.UUID | None = None,
    anchored_to: StudentContext | None = None,
) -> uuid.UUID:
    """One fact through the only door there is. `learned_from` makes it Eulen's inference;
    without it, it is the student's own entry."""
    async with database.session() as session:
        memory = await service.add(
            session,
            student,
            content=content,
            category=MemoryCategory.PREFERENCE,
            source_turn_id=learned_from,
            anchored_to=anchored_to,
        )
        return memory.id


async def _stored(database: Database, student: uuid.UUID) -> list[str]:
    async with database.session() as session:
        return sorted(entry.memory.content for entry in await service.held(session, student))


async def _superseded(database: Database, student: uuid.UUID) -> list[str]:
    async with database.session() as session:
        found = await session.execute(
            select(UserMemory.content).where(
                UserMemory.user_id == student, UserMemory.status == MemoryStatus.SUPERSEDED
            )
        )
        return sorted(found.scalars().all())


async def _learn(database: Database, student: uuid.UUID, content: str) -> lifecycle.Outcome:
    """The extraction judge adding a fact, exactly as the job applies its judgement."""
    async with database.session() as session:
        return await lifecycle.apply(
            session,
            student,
            lifecycle.MemoryJudgement(
                action=lifecycle.MemoryAction.ADD,
                content=content,
                category=MemoryCategory.PREFERENCE,
            ),
            source_turn_id=uuid.uuid4(),
            existing=(),
            context=StudentContext(),
        )


# ----------------------------------------------- who may be given up for room (§32.77) ---


def _fact(*, learned_from: uuid.UUID | None, edited: bool) -> UserMemory:
    return UserMemory(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        content="a fact",
        category=MemoryCategory.PREFERENCE,
        status=MemoryStatus.ACTIVE,
        source_turn_id=learned_from,
        edited_by_student_at=datetime.now(UTC) if edited else None,
    )


@pytest.mark.parametrize(
    ("learned", "edited", "evictable"),
    [
        (False, False, False),  # the student's own words: never
        (True, False, True),  # Eulen's inference, untouched: the only kind
        (True, True, False),  # an inference the student corrected or re-tied: theirs now
        (False, True, False),
    ],
)
def test_only_an_untouched_inference_may_be_given_up(
    learned: bool, edited: bool, evictable: bool
) -> None:
    """A conjunction, not a preference order: a student's fact is not merely last to go."""
    fact = _fact(learned_from=uuid.uuid4() if learned else None, edited=edited)

    assert service.evictable(fact) is evictable


def test_the_real_ceiling_is_two_hundred() -> None:
    assert service.PER_USER_CEILING == 200


# ---------------------------------------------------------- a student's entry (§32.77) ---


async def test_a_student_entry_at_the_ceiling_is_refused_and_writes_nothing(
    database: Database, student: uuid.UUID, small_ceiling: int
) -> None:
    for index in range(small_ceiling):
        await _write(database, student, f"mine {index}")

    with pytest.raises(service.MemoryFullError) as refused:
        await _write(database, student, "one more")

    assert (refused.value.limit, refused.value.stored) == (small_ceiling, small_ceiling)
    assert await _stored(database, student) == [f"mine {index}" for index in range(small_ceiling)]
    assert await _superseded(database, student) == []


async def test_a_student_entry_is_refused_even_when_eulen_could_have_given_something_up(
    database: Database, student: uuid.UUID, small_ceiling: int
) -> None:
    """The student asked for this fact. Superseding an inference to satisfy it would remove
    that inference from the panel — a fact they may have wanted, gone to pay for a request
    they did not know had a price. It is refused; nothing else is touched."""
    for index in range(small_ceiling):
        await _write(database, student, f"inferred {index}", learned_from=uuid.uuid4())

    with pytest.raises(service.MemoryFullError):
        await _write(database, student, "mine")

    assert await _superseded(database, student) == []
    assert len(await _stored(database, student)) == small_ceiling


async def test_facts_set_aside_by_a_move_still_count(
    database: Database, student: uuid.UUID, small_ceiling: int
) -> None:
    """§11.7: a fact from the context the student left is still a row, still stored, still
    theirs to delete. Leaving it out of the count would let a student who changed major hold
    several ceilings' worth."""
    async with database.session() as session:
        left, current = (
            Major(match_key="left", canonical_name_en="Left"),
            Major(match_key="current", canonical_name_en="Current"),
        )
        university = University(match_key="here", canonical_name_en="Here")
        session.add_all([left, current, university])
        await session.flush()
        user = await session.get(User, student)
        assert user is not None
        user.university_id = university.id
        user.major_id = current.id
        left_id = left.id

    for index in range(small_ceiling):
        await _write(
            database, student, f"old {index}", anchored_to=StudentContext(major_id=left_id)
        )
    async with database.session() as session:
        assert not any(entry.applies_now for entry in await service.held(session, student))

    with pytest.raises(service.MemoryFullError):
        await _write(database, student, "new")


async def test_a_superseded_fact_does_not_count(
    database: Database, student: uuid.UUID, small_ceiling: int
) -> None:
    ids = [
        await _write(database, student, f"inferred {index}", learned_from=uuid.uuid4())
        for index in range(small_ceiling)
    ]
    async with database.session() as session:
        stored = await session.get(UserMemory, ids[0])
        assert stored is not None
        await service.supersede(session, stored)

    await _write(database, student, "room for this")

    assert len(await _stored(database, student)) == small_ceiling


async def test_deleting_a_fact_makes_room_and_the_bound_holds_through_recreation(
    database: Database, student: uuid.UUID
) -> None:
    """The student's remedy is real: a hard delete frees exactly one place, and creating and
    deleting again never lets the store grow past the ceiling."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service, "PER_USER_CEILING", 2)
        first = await _write(database, student, "first")
        await _write(database, student, "second")
        with pytest.raises(service.MemoryFullError):
            await _write(database, student, "third")

        for round_ in range(4):
            async with database.session() as session:
                stored = await session.get(UserMemory, first)
                assert stored is not None
                await service.delete(session, stored)
            first = await _write(database, student, f"recreated {round_}")
            with pytest.raises(service.MemoryFullError):
                await _write(database, student, "over")

        assert len(await _stored(database, student)) == 2


# --------------------------------------------------------- the judge's inference (§32.77) ---


async def test_the_judge_gives_up_only_an_untouched_inference(
    database: Database, student: uuid.UUID
) -> None:
    """The student's own entry and an inference they corrected are both older than the
    inference that goes — age is not what protects them."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service, "PER_USER_CEILING", 4)
        await _write(database, student, "mine, oldest")
        corrected = await _write(database, student, "corrected", learned_from=uuid.uuid4())
        await _write(database, student, "untouched, older", learned_from=uuid.uuid4())
        await _write(database, student, "untouched, newer", learned_from=uuid.uuid4())
        async with database.session() as session:
            stored = await session.get(UserMemory, corrected)
            assert stored is not None
            await service.edit(session, stored, content="corrected by the student")

        outcome = await _learn(database, student, "something new")

    assert outcome.action is lifecycle.MemoryAction.ADD
    assert await _superseded(database, student) == ["untouched, older"]
    assert len(await _stored(database, student)) == 4
    assert "mine, oldest" in await _stored(database, student)
    assert "corrected by the student" in await _stored(database, student)


async def test_a_store_full_of_facts_the_student_owns_teaches_the_judge_nothing(
    database: Database, student: uuid.UUID
) -> None:
    """Declining is the honest outcome: nothing a student wrote or corrected is given up for
    an inference, and the judge is not made to pretend it remembered."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service, "PER_USER_CEILING", 2)
        await _write(database, student, "mine")
        corrected = await _write(
            database, student, "inferred, corrected", learned_from=uuid.uuid4()
        )
        async with database.session() as session:
            stored = await session.get(UserMemory, corrected)
            assert stored is not None
            await service.edit(session, stored, anchored_to=StudentContext())

        outcome = await _learn(database, student, "something new")

    assert outcome.action is lifecycle.MemoryAction.NOOP
    assert outcome.memory is None
    assert await _stored(database, student) == ["inferred, corrected", "mine"]
    assert await _superseded(database, student) == []


async def test_a_students_edit_marks_a_fact_theirs_and_the_judges_revision_does_not(
    database: Database, student: uuid.UUID
) -> None:
    fact = await _write(database, student, "inferred", learned_from=uuid.uuid4())

    async def marked() -> datetime | None:
        async with database.session() as session:
            stored = await session.get(UserMemory, fact)
            assert stored is not None
            return stored.edited_by_student_at

    async with database.session() as session:
        stored = await session.get(UserMemory, fact)
        assert stored is not None
        await service.edit(session, stored, content="revised", actor=service.ACTOR_SYSTEM)
    assert await marked() is None, "Eulen revising its own inference does not make it the student's"

    async with database.session() as session:
        stored = await session.get(UserMemory, fact)
        assert stored is not None
        await service.edit(session, stored, anchored_to=StudentContext())
    assert await marked() is not None


# ----------------------------------------------------------------- concurrency ---


async def test_concurrent_student_entries_cannot_overshoot_the_ceiling(
    database: Database, student: uuid.UUID, small_ceiling: int
) -> None:
    """The count and the insert are one decision per student. Without the lock, every one of
    these would read the same count and all of them would fit."""

    async def attempt(index: int) -> bool:
        try:
            await _write(database, student, f"concurrent {index}")
        except service.MemoryFullError:
            return False
        return True

    results = await asyncio.gather(*(attempt(index) for index in range(small_ceiling + 5)))

    assert results.count(True) == small_ceiling
    assert len(await _stored(database, student)) == small_ceiling


async def test_panel_writes_and_the_judge_racing_never_overshoot_or_lose_a_student_entry(
    database: Database, student: uuid.UUID
) -> None:
    """Both writers at once, at a ceiling both keep hitting. However they interleave the
    store ends exactly full, every student entry that was accepted is still there, and the
    only thing ever given up is an inference."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service, "PER_USER_CEILING", 4)

        async def panel(index: int) -> str | None:
            try:
                await _write(database, student, f"student {index}")
            except service.MemoryFullError:
                return None
            return f"student {index}"

        async def judge(index: int) -> None:
            await _learn(database, student, f"inferred {index}")

        outcomes = await asyncio.gather(
            *(panel(index) for index in range(4)),
            *(judge(index) for index in range(4)),
        )

    accepted = {outcome for outcome in outcomes if isinstance(outcome, str)}
    stored = await _stored(database, student)
    assert len(stored) == 4, "full, and never over"
    assert accepted <= set(stored), "an accepted student entry is never given up"
    async with database.session() as session:
        gone = await session.scalars(
            select(UserMemory.source_turn_id).where(UserMemory.status == MemoryStatus.SUPERSEDED)
        )
        assert all(turn is not None for turn in gone), "only inferences are ever superseded"


# ------------------------------------------------------------ no way around the door ---


def test_nothing_but_add_constructs_a_memory() -> None:
    """The ceiling holds for every writer because there is one writer.

    A property of the source tree, not a promise about the callers we know of: a route, a job
    or an import path added later that built a `UserMemory` itself would bypass the count, the
    lock and the refusal without any test noticing, and this is the test that does.
    """
    permitted = {
        REPOSITORY_ROOT / "eulen" / "memory" / "service.py",
        REPOSITORY_ROOT / "eulen" / "memory" / "models.py",
    }
    construction = re.compile(
        r"(?<!class )\bUserMemory\(|\binsert\(\s*UserMemory\b|\bINSERT\s+INTO\s+user_memories\b",
        re.IGNORECASE,
    )

    offenders = [
        str(path.relative_to(REPOSITORY_ROOT))
        for path in (REPOSITORY_ROOT / "eulen").rglob("*.py")
        if path not in permitted and construction.search(path.read_text(encoding="utf-8"))
    ]

    assert offenders == []
    service_source = (REPOSITORY_ROOT / "eulen" / "memory" / "service.py").read_text(
        encoding="utf-8"
    )
    assert construction.search(service_source), "the scan can see the one place that does"


# --------------------------------------------------------------------- size (§11.5) ---


def test_a_fact_is_bounded_in_size_whoever_wrote_it() -> None:
    """The ceiling bounds how many facts there are; this bounds how large. The panel always
    had it and the judge did not, so 200 facts could have been 200 documents."""
    assert MemoryCreate(content="x" * MAX_FACT_LENGTH).content
    assert MemoryPatch(content="x" * MAX_FACT_LENGTH).content
    with pytest.raises(ValidationError):
        MemoryCreate(content="x" * (MAX_FACT_LENGTH + 1))
    with pytest.raises(ValidationError):
        MemoryPatch(content="x" * (MAX_FACT_LENGTH + 1))
    with pytest.raises(ValidationError):
        lifecycle.MemoryJudgement(
            action=lifecycle.MemoryAction.ADD, content="x" * (MAX_FACT_LENGTH + 1)
        )
    assert lifecycle.MemoryJudgement(
        action=lifecycle.MemoryAction.ADD, content="x" * MAX_FACT_LENGTH
    ).content


# ------------------------------- making room against a panel change in flight (§32.77) ---


async def test_making_room_waits_for_a_correction_in_flight_and_spares_the_fact_it_touched(
    database: Database, student: uuid.UUID, small_ceiling: int
) -> None:
    """The fact chosen to give up is read without a lock, so the panel may be correcting it
    at that moment. It is locked and read again before it goes: the correction makes it the
    student's, and the next untouched inference goes instead."""
    older = await _write(database, student, "older inference", learned_from=uuid.uuid4())
    await _write(database, student, "newer inference", learned_from=uuid.uuid4())
    await _write(database, student, "mine")

    async with database.session() as panel:
        current = await service.locked(panel, student, older)
        assert current is not None
        await service.edit(panel, current, content="corrected by the student")
        learning = asyncio.create_task(_learn(database, student, "something new"))
        await until_waiting_on_a_lock(database)

    assert (await learning).action is lifecycle.MemoryAction.ADD
    assert await _superseded(database, student) == ["newer inference"]
    assert "corrected by the student" in await _stored(database, student)


async def test_making_room_waits_for_a_delete_in_flight_and_lets_it_make_the_room(
    database: Database, student: uuid.UUID, small_ceiling: int
) -> None:
    """A delete committed while the judge waited has made the room itself: nothing else is
    given up, and the stale row is never written to — which used to fail the job."""
    older = await _write(database, student, "older inference", learned_from=uuid.uuid4())
    await _write(database, student, "newer inference", learned_from=uuid.uuid4())
    await _write(database, student, "mine")

    async with database.session() as panel:
        current = await service.locked(panel, student, older)
        assert current is not None
        await service.delete(panel, current)
        learning = asyncio.create_task(_learn(database, student, "something new"))
        await until_waiting_on_a_lock(database)

    assert (await learning).action is lifecycle.MemoryAction.ADD
    assert await _superseded(database, student) == []
    assert await _stored(database, student) == ["mine", "newer inference", "something new"]
