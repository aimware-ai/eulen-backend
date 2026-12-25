"""§11's memory layer: ranking, precedence and the two deletions.

Two of the plan's named verifications land here:

- **Memory precedence** — a `safety_sensitive` row cannot override a guardrail (§8.5).
- **Retention semantics** — a memory delete is a **hard** delete, while a system-initiated
  supersession is not (§4.6, §11.3).

The third one the plan names — that the write path is a security boundary, so externally
fetched content is never a memory-extraction candidate (§11.8) — is asserted in
`tests/eulen/chat/test_jobs.py`, with the function that enforces it: `candidate_from` reads a
turn's role and its deletion, which is the conversation block's own rule, and it lives there
(`EULEN_MODULAR_MONOLITH.md` B7). §11.3's claim is asserted beside it for the same reason.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.events import streams
from eulen.accounts.events.memory_outbox import PendingMemoryEvent
from eulen.accounts.models import Major, Role, University, User
from eulen.accounts.service import ProfileEdit, apply_profile_edit
from eulen.data.engine import Database
from eulen.memory import lifecycle, service
from eulen.memory.models import (
    EMBEDDING_DIMENSIONS,
    MemoryAnchor,
    MemoryCategory,
    MemoryStatus,
    StudentContext,
    UserMemory,
)
from tests.conftest import until_waiting_on_a_lock

pytestmark = pytest.mark.usefixtures("database")

LEXING = service.Lexing(english="english", arabic="arabic")
"""The corpus's default text-search configurations, which the keyword arm lexes with."""

MODEL = "test/embedding-model"
"""The model every stored and query vector here is attributed to (§32.14)."""


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _add(
    database: Database,
    student: uuid.UUID,
    content: str,
    category: MemoryCategory = MemoryCategory.PREFERENCE,
    embedding: list[float] | None = None,
    anchored_to: StudentContext | None = None,
    learned_from: uuid.UUID | None = None,
) -> UserMemory:
    """A stored fact: the student's own entry, or — with `learned_from` — one Eulen inferred
    from that turn, which is the only kind the ceiling ever lets it give up (§32.77)."""
    async with database.session() as session:
        memory = await service.add(
            session,
            student,
            content=content,
            category=category,
            source_turn_id=learned_from,
            embedding=embedding,
            embedding_model=MODEL if embedding is not None else None,
            anchored_to=anchored_to,
        )
        session.expunge(memory)
        return memory


async def _university(database: Database, name: str) -> uuid.UUID:
    """A reference entity, as `ReferenceResolver` would have made it."""
    async with database.session() as session:
        entity = University(match_key=name.casefold(), canonical_name_en=name)
        session.add(entity)
        await session.flush()
        return entity.id


async def _major(database: Database, name: str) -> uuid.UUID:
    async with database.session() as session:
        entity = Major(match_key=name.casefold(), canonical_name_en=name)
        session.add(entity)
        await session.flush()
        return entity.id


async def _studies(
    database: Database,
    student: uuid.UUID,
    *,
    university: uuid.UUID | None = None,
    major: uuid.UUID | None = None,
) -> None:
    """Put the student's profile where the test needs it (both axes, so `None` clears one)."""
    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        user.university_id = university
        user.major_id = major


async def _contents(database: Database, student: uuid.UUID, *, query: str = "") -> list[str]:
    """What a turn would be shown for this student, by content and sorted.

    Sorted because these tests are about *which* facts apply, and the order among equally
    relevant facts is recency (§11.5) — a property `test_recency_breaks_a_tie_toward_the_newer_fact`
    owns.
    """
    async with database.session() as session:
        ranked = await service.retrieve(session, student, lexing=LEXING, query=query, top_k=50)
    return sorted(entry.content for entry in ranked)


# ------------------------------------------------------------ precedence (§8.5, §29.2) ---


async def test_a_safety_sensitive_row_never_reaches_a_turn(
    database: Database, student: uuid.UUID
) -> None:
    """§8.5: a `safety_sensitive` row can never override a guardrail.

    Enforced by withholding it from the selection entirely, which is what "deterministically
    at the point memory is applied" means — the extraction step's judgement is not what
    decides this, an `if` is.
    """
    await _add(database, student, "ordinary preference about worked examples")
    await _add(
        database,
        student,
        "something the guardrails would have to weigh",
        MemoryCategory.SAFETY_SENSITIVE,
    )

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="worked examples", top_k=8
        )

    contents = [entry.content for entry in ranked]
    assert "ordinary preference about worked examples" in contents
    assert all(entry.category is not MemoryCategory.SAFETY_SENSITIVE for entry in ranked)


async def test_the_precedence_check_is_a_function_of_the_row_alone(
    database: Database, student: uuid.UUID
) -> None:
    """No input other than the category can make a `safety_sensitive` row applicable."""
    memory = await _add(database, student, "x", MemoryCategory.SAFETY_SENSITIVE)

    assert not service.applicable(memory)


async def test_the_conflict_is_resolved_silently(database: Database, student: uuid.UUID) -> None:
    """§12.2 of the blueprint: no error is surfaced and no override UI exists.

    A withheld fact produces a shorter selection, not a signal — so nothing downstream has
    anything to render, which is the point.
    """
    await _add(database, student, "withheld", MemoryCategory.SAFETY_SENSITIVE)

    async with database.session() as session:
        ranked = await service.retrieve(session, student, lexing=LEXING, query="withheld", top_k=8)

    assert ranked == ()


# ------------------------------------------------------------ retrieval (§11.5, §11.6) ---


async def test_retrieval_is_capped_at_top_k(database: Database, student: uuid.UUID) -> None:
    """§11.5: never "inject everything stored about this student"."""
    for index in range(20):
        await _add(database, student, f"fact number {index} about engineering")

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="engineering", top_k=5
        )

    assert len(ranked) == 5


async def test_keyword_overlap_ranks_the_relevant_fact_first(
    database: Database, student: uuid.UUID
) -> None:
    """The primary arm, because the store is structured-fact-primary (§11.2)."""
    await _add(database, student, "prefers worked examples in mechanics")
    await _add(database, student, "lives in Amman")

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="worked examples in mechanics please", top_k=2
        )

    assert ranked[0].content == "prefers worked examples in mechanics"


async def test_ranking_without_an_embedding_still_ranks(
    database: Database, student: uuid.UUID
) -> None:
    """§11.6's degradation, one level down: less precise ranking, never an absent one."""
    await _add(database, student, "studies mechanical engineering")

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="mechanical engineering", top_k=5, embedding=None
        )

    assert len(ranked) == 1


async def test_a_row_without_an_embedding_still_ranks_beside_one_that_has_it(
    database: Database, student: uuid.UUID
) -> None:
    """§11.4: a row "remains readable and rankable" while its vector catches up."""
    await _add(database, student, "studies engineering", embedding=[0.0] * EMBEDDING_DIMENSIONS)
    await _add(database, student, "studies engineering too")

    async with database.session() as session:
        ranked = await service.retrieve(
            session,
            student,
            lexing=LEXING,
            query="studies engineering",
            top_k=5,
            embedding=[0.1] * EMBEDDING_DIMENSIONS,
            embedding_model=MODEL,
        )

    assert len(ranked) == 2


async def test_the_selection_is_stable_between_identical_turns(
    database: Database, student: uuid.UUID
) -> None:
    """Region B's bytes change when this selection changes (§8.2).

    A selection that reshuffled equal-scoring facts would invalidate the prefix cache on
    turns where nothing had actually changed.
    """
    for index in range(6):
        await _add(database, student, f"unrelated fact {index}")

    async with database.session() as session:
        first = await service.retrieve(
            session, student, lexing=LEXING, query="something else", top_k=4
        )
        second = await service.retrieve(
            session, student, lexing=LEXING, query="something else", top_k=4
        )

    assert [entry.id for entry in first] == [entry.id for entry in second]


async def test_recency_breaks_a_tie_toward_the_newer_fact(
    database: Database, student: uuid.UUID
) -> None:
    """The smallest term, and a tiebreaker rather than a ranking (§11.5)."""
    old = await _add(database, student, "identical wording here")
    new = await _add(database, student, "identical wording here")

    async with database.session() as session:
        stored = await session.get(UserMemory, old.id)
        assert stored is not None
        stored.updated_at = datetime.now(UTC) - timedelta(days=180)
        await session.flush()

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="identical wording here", top_k=2
        )

    assert ranked[0].id == new.id


# --------------------------------------- recency is the fact's, never the row's (§11.5) ---


async def _age(database: Database, memory_id: uuid.UUID, *, days: int) -> datetime:
    """Make a fact last said `days` ago, and return that instant."""
    stamp = datetime.now(UTC) - timedelta(days=days)
    async with database.session() as session:
        stored = await session.get(UserMemory, memory_id)
        assert stored is not None
        stored.updated_at = stamp
    return stamp


async def _embed(database: Database, student: uuid.UUID, memory_id: uuid.UUID) -> None:
    """A vector landing for the fact's unchanged words, as `embed_memory` writes one."""
    async with database.session() as session:
        current = await service.locked(session, student, memory_id)
        assert current is not None
        await service.apply_embedding(session, current, [0.2] * EMBEDDING_DIMENSIONS, model=MODEL)


async def test_a_vector_landing_on_unchanged_words_leaves_the_fact_as_old_as_it_was(
    database: Database, student: uuid.UUID
) -> None:
    """The defect this holds: `updated_at` carried an `onupdate`, so the embedding written
    after every fact — and every re-embedding pass — made an untouched fact look newly said."""
    memory = await _add(database, student, "prefers examples")
    said = await _age(database, memory.id, days=90)

    await _embed(database, student, memory.id)

    stored = await _stored(database, memory.id)
    assert stored is not None and stored.embedding is not None
    assert stored.updated_at == said


async def test_a_supersession_leaves_the_fact_as_old_as_it_was(
    database: Database, student: uuid.UUID
) -> None:
    """A system resolution is bookkeeping on the row; the audit trail keeps when the fact was
    last said, not when Eulen retired it."""
    memory = await _add(
        database, student, "preparing for the March exam", learned_from=uuid.uuid4()
    )
    said = await _age(database, memory.id, days=30)

    async with database.session() as session:
        current = await service.locked(session, student, memory.id)
        assert current is not None
        await service.supersede(session, current)

    stored = await _stored(database, memory.id)
    assert stored is not None and stored.status is MemoryStatus.SUPERSEDED
    assert stored.updated_at == said


@pytest.mark.parametrize("actor", [service.ACTOR_STUDENT, service.ACTOR_SYSTEM])
async def test_an_edit_makes_the_fact_recent_again_whoever_made_it(
    database: Database, student: uuid.UUID, actor: str
) -> None:
    """The one thing that should move it: the student, or the judge hearing them, said it again."""
    memory = await _add(database, student, "prefers examples")
    said = await _age(database, memory.id, days=90)

    async with database.session() as session:
        current = await service.locked(session, student, memory.id)
        assert current is not None
        await service.edit(session, current, standing=True, actor=actor)

    stored = await _stored(database, memory.id)
    assert stored is not None
    assert stored.updated_at > said + timedelta(days=89)


async def test_a_vector_does_not_lift_an_older_fact_over_a_newer_one(
    database: Database, student: uuid.UUID
) -> None:
    """Recency breaks a tie toward what was said more recently — not toward whichever fact's
    vector happened to land last."""
    old = await _add(database, student, "identical wording here")
    new = await _add(database, student, "identical wording here")
    await _age(database, old.id, days=180)
    await _embed(database, student, old.id)

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="identical wording here", top_k=2
        )

    assert [entry.id for entry in ranked] == [new.id, old.id]


async def test_a_vector_does_not_keep_an_old_standing_fact_in_the_slot(
    database: Database, student: uuid.UUID
) -> None:
    """The slot keeps the most recently *said* `STANDING_LIMIT`; a re-embedding pass over the
    oldest must not push a newer one out of it."""
    limit = service.STANDING_LIMIT
    stood = [
        await _stand(database, student, f"answer style rule {index}", age_days=index + 1)
        for index in range(limit + 1)
    ]
    await _embed(database, student, stood[limit].id)

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="nothing in common", top_k=1
        )

    assert [entry.id for entry in ranked if entry.standing] == [m.id for m in stood[:limit]]


async def test_a_vector_does_not_spare_the_least_recent_fact_from_making_room(
    database: Database, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the ceiling the least recently said inference is given up (§32.77). Its vector
    arriving late is not the student saying it again."""
    monkeypatch.setattr(service, "PER_USER_CEILING", 3)
    facts = [
        await _add(database, student, f"inferred fact {index}", learned_from=uuid.uuid4())
        for index in range(3)
    ]
    for index, memory in enumerate(facts):
        await _age(database, memory.id, days=30 - index)
    await _embed(database, student, facts[0].id)

    async with database.session() as session:
        given_up = await service.make_room(session, student)

    assert given_up is not None and given_up.id == facts[0].id


async def _stand(
    database: Database, student: uuid.UUID, content: str, *, age_days: int
) -> UserMemory:
    """A standing fact (§11.5, B6), last updated `age_days` ago."""
    async with database.session() as session:
        memory = await service.add(
            session,
            student,
            content=content,
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
            standing=True,
        )
        memory.updated_at = datetime.now(UTC) - timedelta(days=age_days)
        await session.flush()
        session.expunge(memory)
        return memory


async def test_standing_facts_are_always_included_ahead_of_the_ranked_selection(
    database: Database, student: uuid.UUID
) -> None:
    """B6 D3: relevance cannot find "always show the units", so it is never ranked for."""
    await _stand(database, student, "Wants units carried through every calculation", age_days=90)
    for index in range(5):
        await _add(database, student, f"statics beam load note {index}")

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="statics beam load note", top_k=2
        )

    assert [entry.standing for entry in ranked] == [True, False, False]
    assert ranked[0].content == "Wants units carried through every calculation"


async def test_the_standing_slot_keeps_the_most_recent_and_ranks_the_rest(
    database: Database, student: uuid.UUID
) -> None:
    """At most `STANDING_LIMIT` are pinned, newest first; an older one competes like any fact."""
    limit = service.STANDING_LIMIT
    stood = [
        await _stand(database, student, f"answer style rule {index}", age_days=index + 1)
        for index in range(limit + 1)
    ]

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="nothing in common", top_k=1
        )

    pinned = [entry.id for entry in ranked if entry.standing]
    assert pinned == [memory.id for memory in stood[:limit]]
    assert [entry.id for entry in ranked if not entry.standing] == [stood[limit].id]


async def test_the_keyword_arm_matches_an_inflected_word(
    database: Database, student: uuid.UUID
) -> None:
    """Lexed by Postgres's own configuration (§10.5), so "studies" meets "studying"."""
    await _add(database, student, "Studies thermodynamics problems at night")
    await _add(database, student, "Lives near the campus gate")

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="I am studying a thermodynamic problem", top_k=1
        )

    assert ranked[0].content == "Studies thermodynamics problems at night"


async def test_the_keyword_arm_lexes_arabic_with_the_arabic_configuration(
    database: Database, student: uuid.UUID
) -> None:
    """§22.1: both languages are equal, so Arabic is lexed by the Arabic configuration.

    The query shares no word with the other fact: Postgres's stock `arabic` configuration keeps
    particles such as «في», so a shared particle would count as overlap — a property of the
    configuration the corpus's lexical arm uses too, measured on §10.13's memory arm.
    """
    await _add(database, student, "يدرس مادة الإشارات والأنظمة")
    await _add(database, student, "يسكن في الزرقاء")

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="أراجع الإشارات اليوم", top_k=1
        )

    assert ranked[0].content == "يدرس مادة الإشارات والأنظمة"


async def test_a_vector_from_another_model_never_ranks_a_fact(
    database: Database, student: uuid.UUID
) -> None:
    """§32.14: two models' vectors are not comparable, so a stale one is not used at all."""
    vector = [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)
    async with database.session() as session:
        stale = await service.add(
            session,
            student,
            content="alpha",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
            embedding=vector,
            embedding_model="an/older-model",
        )
        current = await service.add(
            session,
            student,
            content="beta",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
            embedding=vector,
            embedding_model=MODEL,
        )
        same_instant = datetime.now(UTC) - timedelta(days=1)
        stale.updated_at = same_instant
        current.updated_at = same_instant
        await session.flush()

    async with database.session() as session:
        ranked = await service.retrieve(
            session,
            student,
            lexing=LEXING,
            query="unrelated",
            top_k=2,
            embedding=vector,
            embedding_model=MODEL,
        )

    assert ranked[0].content == "beta"
    assert ranked[0].score - ranked[1].score == pytest.approx(service.VECTOR_WEIGHT, abs=1e-6)


async def test_a_vector_is_never_stored_without_the_model_that_made_it(
    database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        with pytest.raises(ValueError, match="model that made it"):
            await service.add(
                session,
                student,
                content="x",
                category=MemoryCategory.PREFERENCE,
                source_turn_id=None,
                embedding=[0.1] * EMBEDDING_DIMENSIONS,
            )


async def test_editing_the_text_forgets_which_model_embedded_it(
    database: Database, student: uuid.UUID
) -> None:
    memory = await _add(database, student, "old words", embedding=[0.5] * EMBEDDING_DIMENSIONS)
    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        await service.edit(session, stored, content="new words", standing=True)
        assert stored.embedding is None
        assert stored.embedding_model is None
        assert stored.standing is True


# ---------------------------------------- the two deletions (§4.6, §11.3, §29.2) ---


async def test_a_student_delete_is_a_real_delete(database: Database, student: uuid.UUID) -> None:
    """§4.6: **hard**. A student pressing that button gets a real delete, never a flag."""
    memory = await _add(database, student, "forget this")

    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        await service.delete(session, stored)

    async with database.session() as session:
        assert await session.get(UserMemory, memory.id) is None


async def test_a_system_supersession_keeps_the_row(database: Database, student: uuid.UUID) -> None:
    """§11.3: a different operation with a different actor, preserving the audit trail.

    The question it exists to answer is a real one a student asks — "why does it think I'm
    still in my old major" — and a deleted row cannot answer it.
    """
    memory = await _add(database, student, "studying physics", MemoryCategory.PROFILE_FACT)

    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        await service.supersede(session, stored)

    async with database.session() as session:
        retained = await session.get(UserMemory, memory.id)
        assert retained is not None
        assert retained.status is MemoryStatus.SUPERSEDED
        assert await service.held(session, student) == []


# ------------------------------------- the context a fact was learned under (§11.7) ---


async def test_a_change_of_university_sets_a_fact_aside_and_changing_back_restores_it(
    database: Database, student: uuid.UUID
) -> None:
    """§11.7: the turn is shown what applies to the student *now*, and nothing is written
    when they move — so moving back is the whole of the undo."""
    just = await _university(database, "JUST")
    yarmouk = await _university(database, "Yarmouk University")
    await _studies(database, student, university=just)
    await _add(
        database, student, "the library at JUST closes at ten", anchored_to=StudentContext(just)
    )
    await _add(database, student, "prefers worked examples")
    everything = ["prefers worked examples", "the library at JUST closes at ten"]

    assert await _contents(database, student) == everything

    await _studies(database, student, university=yarmouk)
    assert await _contents(database, student) == ["prefers worked examples"]

    await _studies(database, student, university=just)
    assert await _contents(database, student) == everything


async def test_a_major_fact_survives_a_change_of_university_and_a_programme_fact_does_not(
    database: Database, student: uuid.UUID
) -> None:
    """The two axes are independent: a transfer keeps the field of study, a change of major
    keeps the campus, and a fact about the programme itself needs both to be unchanged."""
    just = await _university(database, "JUST")
    yarmouk = await _university(database, "Yarmouk University")
    mechanical = await _major(database, "Mechanical Engineering")
    physics = await _major(database, "Physics")
    await _studies(database, student, university=just, major=mechanical)
    await _add(
        database, student, "finds statics hard", anchored_to=StudentContext(major_id=mechanical)
    )
    await _add(database, student, "the library closes at ten", anchored_to=StudentContext(just))
    await _add(
        database,
        student,
        "takes statics with Dr Ahmad",
        anchored_to=StudentContext(just, mechanical),
    )

    await _studies(database, student, university=yarmouk, major=mechanical)
    assert await _contents(database, student) == ["finds statics hard"]

    await _studies(database, student, university=just, major=physics)
    assert await _contents(database, student) == ["the library closes at ten"]

    await _studies(database, student, university=yarmouk, major=physics)
    assert await _contents(database, student) == []


async def test_clearing_the_university_sets_its_facts_aside_and_leaves_the_rest(
    database: Database, student: uuid.UUID
) -> None:
    """A student who removes their university from the profile is not "at" it any more, and
    a fact that depends on it is not applied to an unknown."""
    just = await _university(database, "JUST")
    await _studies(database, student, university=just)
    await _add(database, student, "the library closes at ten", anchored_to=StudentContext(just))
    await _add(database, student, "lives in Irbid")

    await _studies(database, student, university=None)

    assert await _contents(database, student) == ["lives in Irbid"]


async def test_the_panel_read_lists_a_fact_that_is_set_aside_and_says_so(
    database: Database, student: uuid.UUID
) -> None:
    """§4.6: what Eulen holds, the student can see, correct and delete — applied or not."""
    just = await _university(database, "JUST")
    yarmouk = await _university(database, "Yarmouk University")
    await _studies(database, student, university=yarmouk)
    await _add(database, student, "the library closes at ten", anchored_to=StudentContext(just))
    await _add(database, student, "lives in Irbid")

    async with database.session() as session:
        entries = await service.held(session, student)
        applied = await service.comparison_set(
            session,
            student,
            message="the library",
            limit=10,
            lexing=LEXING,
        )

    assert {entry.memory.content: entry.applies_now for entry in entries} == {
        "the library closes at ten": False,
        "lives in Irbid": True,
    }
    assert [memory.content for memory in applied] == ["lives in Irbid"]


async def test_a_fact_from_another_context_does_not_take_a_selection_slot(
    database: Database, student: uuid.UUID
) -> None:
    """§11.5's cap is on what is *applied*: a student who changed major does not lose their
    top-k places to the old major's coursework, however well it matches the question."""
    mechanical = await _major(database, "Mechanical Engineering")
    physics = await _major(database, "Physics")
    just = await _university(database, "JUST")
    await _studies(database, student, university=just, major=physics)
    for index in range(3):
        await _add(
            database,
            student,
            f"statics beam bending moment note {index}",
            anchored_to=StudentContext(major_id=mechanical),
        )
    await _add(database, student, "prefers short answers")

    async with database.session() as session:
        ranked = await service.retrieve(
            session, student, lexing=LEXING, query="statics beam bending moment note", top_k=1
        )

    assert [entry.content for entry in ranked] == ["prefers short answers"]


async def test_a_change_of_university_or_major_writes_nothing_to_memory(
    database: Database, student: uuid.UUID
) -> None:
    """§11.7's central property, asserted on the rows: after a real profile edit every fact
    is byte-for-byte what it was — status, anchors, text and `updated_at` — and the only
    thing that differs is that `held` no longer applies the ones from the old context."""
    just = await _university(database, "JUST")
    await _studies(database, student, university=just)
    await _add(database, student, "the library closes at ten", anchored_to=StudentContext(just))
    await _add(database, student, "lives in Irbid")
    async with database.session() as session:
        # A profile that is whole but for the edit: a lecturer's needs a country and a university.
        user = await session.get(User, student)
        assert user is not None
        user.country, user.role = "JO", Role.LECTURER
        yarmouk = University(
            match_key="yarmouk university", canonical_name_en="Yarmouk University", curated=True
        )
        session.add(yarmouk)
        await session.flush()
        yarmouk_id = yarmouk.id

    async def snapshot() -> list[tuple[Any, ...]]:
        async with database.session() as session:
            found = await session.execute(
                select(
                    UserMemory.id,
                    UserMemory.content,
                    UserMemory.status,
                    UserMemory.university_id,
                    UserMemory.major_id,
                    UserMemory.updated_at,
                ).order_by(UserMemory.content)
            )
            return [tuple(row) for row in found.all()]

    before = await snapshot()

    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        update = await apply_profile_edit(session, user, ProfileEdit(university_id=yarmouk_id))
        assert update.context_signal is not None

    assert await snapshot() == before
    assert await _contents(database, student) == ["lives in Irbid"]


# ------------------------------------- what the judge files and revises (§11.3, §11.7) ---


async def test_a_fact_the_judge_ties_to_the_university_is_filed_under_the_students_own(
    database: Database, student: uuid.UUID
) -> None:
    just = await _university(database, "JUST")
    mechanical = await _major(database, "Mechanical Engineering")
    context = StudentContext(just, mechanical)

    async def filed(anchor: MemoryAnchor | None) -> UserMemory:
        async with database.session() as session:
            outcome = await lifecycle.apply(
                session,
                student,
                lifecycle.MemoryJudgement(
                    action=lifecycle.MemoryAction.ADD,
                    content=f"a fact about {anchor}",
                    category=MemoryCategory.PROFILE_FACT,
                    anchor=anchor,
                ),
                source_turn_id=uuid.uuid4(),
                existing=(),
                context=context,
            )
            assert outcome.memory is not None
            session.expunge(outcome.memory)
            return outcome.memory

    assert MemoryAnchor.of(*_ids(await filed(None))) is MemoryAnchor.GENERAL
    assert MemoryAnchor.of(*_ids(await filed(MemoryAnchor.GENERAL))) is MemoryAnchor.GENERAL
    assert (await filed(MemoryAnchor.UNIVERSITY)).university_id == just
    assert (await filed(MemoryAnchor.MAJOR)).major_id == mechanical
    both = await filed(MemoryAnchor.UNIVERSITY_AND_MAJOR)
    assert (both.university_id, both.major_id) == (just, mechanical)


def _ids(memory: UserMemory) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    return memory.university_id, memory.major_id


async def test_a_fact_tied_to_a_university_the_profile_lacks_is_not_tied_to_a_guess(
    database: Database, student: uuid.UUID
) -> None:
    """The profile is optional (§5.4). A student who never named a university still has
    facts worth remembering, and none of them can honestly depend on one."""
    async with database.session() as session:
        outcome = await lifecycle.apply(
            session,
            student,
            lifecycle.MemoryJudgement(
                action=lifecycle.MemoryAction.ADD,
                content="the library closes at ten",
                anchor=MemoryAnchor.UNIVERSITY,
            ),
            source_turn_id=uuid.uuid4(),
            existing=(),
            context=StudentContext(),
        )

    assert outcome.memory is not None
    assert _ids(outcome.memory) == (None, None)


async def test_an_update_keeps_what_the_fact_depended_on_unless_the_judge_says_otherwise(
    database: Database, student: uuid.UUID
) -> None:
    just = await _university(database, "JUST")
    context = StudentContext(university_id=just)
    original = await _add(
        database, student, "the library closes at ten", anchored_to=StudentContext(just)
    )

    async def revise(anchor: MemoryAnchor | None) -> UserMemory:
        async with database.session() as session:
            stored = await session.get(UserMemory, original.id)
            assert stored is not None
            outcome = await lifecycle.apply(
                session,
                student,
                lifecycle.MemoryJudgement(
                    action=lifecycle.MemoryAction.UPDATE,
                    content="the library closes at eleven",
                    target_id=original.id,
                    anchor=anchor,
                ),
                source_turn_id=uuid.uuid4(),
                existing=(stored,),
                context=context,
            )
            assert outcome.memory is not None
            session.expunge(outcome.memory)
            return outcome.memory

    assert (await revise(None)).university_id == just
    assert (await revise(MemoryAnchor.GENERAL)).university_id is None
    assert (await revise(MemoryAnchor.UNIVERSITY)).university_id == just


async def test_the_judges_revision_is_logged_as_the_systems_and_a_panel_edit_as_the_students(
    database: Database, student: uuid.UUID
) -> None:
    """§4.6: the log tells the two actors apart. A revision the judge made used to be filed
    under the student, which is exactly the confusion the distinction exists to prevent."""
    memory = await _add(database, student, "prefers examples")
    await _forget_events(database, student)

    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        await lifecycle.apply(
            session,
            student,
            lifecycle.MemoryJudgement(
                action=lifecycle.MemoryAction.UPDATE,
                content="prefers diagrams",
                target_id=memory.id,
            ),
            source_turn_id=uuid.uuid4(),
            existing=(stored,),
            context=StudentContext(),
        )
        await service.edit(session, stored, content="prefers proofs")

    assert await _events(database, student) == [
        ("edited", service.ACTOR_SYSTEM),
        ("edited", service.ACTOR_STUDENT),
    ]


async def test_changing_only_what_a_fact_depends_on_keeps_its_words_and_its_embedding(
    database: Database, student: uuid.UUID
) -> None:
    """The words did not change, so the vector that describes them is still right."""
    just = await _university(database, "JUST")
    memory = await _add(
        database, student, "the library closes at ten", embedding=[0.5] * EMBEDDING_DIMENSIONS
    )

    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        await service.edit(session, stored, anchored_to=StudentContext(just))

    async with database.session() as session:
        edited = await session.get(UserMemory, memory.id)
        assert edited is not None
        assert edited.content == "the library closes at ten"
        assert edited.embedding is not None
        assert edited.university_id == just


async def test_an_edit_can_make_a_fact_depend_on_nothing(
    database: Database, student: uuid.UUID
) -> None:
    """`StudentContext()` is a whole answer, not an absent one: how a fact set aside by a
    move is brought back for good."""
    just = await _university(database, "JUST")
    memory = await _add(database, student, "lives in Irbid", anchored_to=StudentContext(just))

    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        await service.edit(session, stored, anchored_to=StudentContext())

    async with database.session() as session:
        edited = await session.get(UserMemory, memory.id)
        assert edited is not None
        assert _ids(edited) == (None, None)


async def test_an_edit_clears_the_embedding_so_it_cannot_describe_stale_words(
    database: Database, student: uuid.UUID
) -> None:
    memory = await _add(
        database, student, "studies physics", embedding=[0.5] * EMBEDDING_DIMENSIONS
    )

    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        await service.edit(session, stored, content="studies chemistry")

    async with database.session() as session:
        updated = await session.get(UserMemory, memory.id)
        assert updated is not None
        assert updated.content == "studies chemistry"
        assert updated.embedding is None


# ------------------------------------------------------------- the judge's authority (§11.3) ---


async def test_the_judge_can_only_act_on_facts_that_exist(
    database: Database, student: uuid.UUID
) -> None:
    """A judgement is a proposal about the rows; the rows are the authority.

    A model that named a fact belonging to somebody else, or one already deleted, has its
    answer discarded rather than applied.
    """
    async with database.session() as session:
        outcome = await lifecycle.apply(
            session,
            student,
            lifecycle.MemoryJudgement(
                action=lifecycle.MemoryAction.UPDATE,
                content="rewritten",
                target_id=uuid.uuid4(),
            ),
            source_turn_id=uuid.uuid4(),
            existing=(),
            context=StudentContext(),
        )

    assert outcome.action is lifecycle.MemoryAction.NOOP


async def test_the_judges_delete_supersedes_rather_than_deleting(
    database: Database, student: uuid.UUID
) -> None:
    """§11.3, §4.6: a model's judgement is never a hard delete."""
    memory = await _add(database, student, "studying physics", MemoryCategory.PROFILE_FACT)

    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        outcome = await lifecycle.apply(
            session,
            student,
            lifecycle.MemoryJudgement(action=lifecycle.MemoryAction.DELETE, target_id=memory.id),
            source_turn_id=uuid.uuid4(),
            existing=(stored,),
            context=StudentContext(),
        )

    assert outcome.action is lifecycle.MemoryAction.DELETE
    async with database.session() as session:
        retained = await session.get(UserMemory, memory.id)
        assert retained is not None, "a judgement never removes a row"
        assert retained.status is MemoryStatus.SUPERSEDED


async def test_an_add_at_the_ceiling_supersedes_the_least_recent(
    database: Database, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§11.5's per-user ceiling: losing the least-recently-relevant fact, not refusing.

    Superseded rather than deleted, because this is a system-initiated resolution.

    **`existing` is what the job really passes — the judge's comparison set, capped at
    `COMPARISON_LIMIT` — not the whole store.** The ceiling used to be tested against that
    list's length, which can never reach a ceiling of two hundred: the guard never fired in
    production, and this test hid it by handing `apply` every row.
    """
    monkeypatch.setattr(service, "PER_USER_CEILING", lifecycle.COMPARISON_LIMIT + 5)
    for index in range(service.PER_USER_CEILING):
        await _add(database, student, f"fact {index}", learned_from=uuid.uuid4())

    async with database.session() as session:
        shown = await service.comparison_set(
            session,
            student,
            message="a new fact",
            limit=lifecycle.COMPARISON_LIMIT,
            lexing=LEXING,
        )
        assert len(shown) < service.PER_USER_CEILING, "the judge sees only part of the store"
        outcome = await lifecycle.apply(
            session,
            student,
            lifecycle.MemoryJudgement(
                action=lifecycle.MemoryAction.ADD,
                content="a new fact",
                category=MemoryCategory.PREFERENCE,
            ),
            source_turn_id=uuid.uuid4(),
            existing=shown,
            context=StudentContext(),
        )

    assert outcome.action is lifecycle.MemoryAction.ADD
    async with database.session() as session:
        stored = await service.held(session, student)
        superseded = (
            (
                await session.execute(
                    select(UserMemory).where(UserMemory.status == MemoryStatus.SUPERSEDED)
                )
            )
            .scalars()
            .all()
        )
    assert len(stored) == service.PER_USER_CEILING, "the ceiling held"
    assert [memory.content for memory in superseded] == ["fact 0"], "the oldest made room"


async def test_below_the_ceiling_nothing_makes_room(database: Database, student: uuid.UUID) -> None:
    await _add(database, student, "a single fact")

    async with database.session() as session:
        assert await service.make_room(session, student) is None
        assert len(await service.held(session, student)) == 1


async def test_a_fact_from_another_context_makes_room_before_one_that_applies(
    database: Database, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact that costs least to lose is the one the student is not benefiting from — even
    when it is newer than one that applies. It is also *counted*: a student who changed major
    twice must not hold three ceilings' worth of rows."""
    monkeypatch.setattr(service, "PER_USER_CEILING", 3)
    mechanical = await _major(database, "Mechanical Engineering")
    physics = await _major(database, "Physics")
    just = await _university(database, "JUST")
    await _studies(database, student, university=just, major=physics)
    await _add(database, student, "applies, oldest", learned_from=uuid.uuid4())
    await _add(database, student, "applies, newer", learned_from=uuid.uuid4())
    await _add(
        database,
        student,
        "from another context, newest",
        anchored_to=StudentContext(major_id=mechanical),
        learned_from=uuid.uuid4(),
    )

    async with database.session() as session:
        victim = await service.make_room(session, student)

    assert victim is not None
    assert victim.content == "from another context, newest"
    assert victim.status is MemoryStatus.SUPERSEDED


# ------------------------------------------ facts that name a context (§11.7, B6 D11) ---


def test_a_fact_names_a_reference_entity_as_whole_words_however_it_was_typed() -> None:
    yarmouk = uuid.uuid4()
    names = {"yarmouk university": yarmouk, "جامعه اليرموك": yarmouk, "law": uuid.uuid4()}

    assert service.naming("Studied at Yarmouk University before.", names) == {yarmouk}
    assert service.naming("كانت تدرس في جامعة اليرموك", names) == {yarmouk}
    assert service.naming("Likes lawn tennis", names) == frozenset()


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("يدرس بالجامعة الأردنية", "الجامعه الاردنيه"),
        ("انتقلت للجامعة الأردنية هذا العام", "الجامعه الاردنيه"),
        ("عضو في نادي النقاش بجامعة اليرموك", "جامعه اليرموك"),
        ("يعمل في إربد وبجامعة اليرموك", "جامعه اليرموك"),
        ("تستعد لامتحان للغة العربية", "اللغه العربيه"),
        ("متفوقة في الصيدلة والطب", "الطب"),
        ("شغوف بالطب", "الطب"),
        ("تستعد للطب", "الطب"),
        ("يدرس فن العمارة", "فن"),
    ],
)
def test_a_name_counts_behind_the_letters_arabic_joins_to_a_word(text: str, name: str) -> None:
    """Arabic writes "at", "to" and "and" as letters on the front of the next word, so a fact that
    says where the student studies usually writes the name with one."""
    named = uuid.uuid4()

    assert service.naming(text, {name: named}) == {named}


def test_a_name_inside_a_longer_one_is_not_named() -> None:
    """A brother at another university whose name holds the student's own says nothing of theirs."""
    names = {"jordan university": uuid.uuid4(), "jordan university of science": uuid.uuid4()}
    fact = "Has a brother at Jordan University of Science and Technology"

    assert service.naming(fact, names) == {names["jordan university of science"]}


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("امتحان الفيزياء بتاريخ الخامس من يناير", "تاريخ"),
        ("مهتمة بحقوق الإنسان", "حقوق"),
        ("يكتب عن كفن فرعوني", "فن"),
        ("وفقه الله في مشروعه", "فقه"),
        ("يحب الطبخ وللطبخ وقت في يومه", "الطب"),
        ("انتقل من جامعة إلى أخرى", "جامعه اليرموك"),
    ],
)
def test_a_word_that_only_looks_like_a_name_does_not_count(text: str, name: str) -> None:
    """Dated the fifth, human rights, a shroud, a blessing, cooking, some other university: tied to
    a university or major they never name, these would be set aside when the student moves."""
    assert service.naming(text, {name: uuid.uuid4()}) == frozenset()


# ------------------------------- how a stale fact retires: binding at write (B6 D11) ---


def test_a_fact_is_bound_to_the_present_university_or_major_its_words_name() -> None:
    yarmouk, law, hashemite = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    names = {"yarmouk university": yarmouk, "law": law, "hashemite university": hashemite}
    present = StudentContext(university_id=yarmouk, major_id=law)
    free = StudentContext()

    def bound(text: str, start: StudentContext = free, at: StudentContext = present) -> object:
        return service.bound(start, text, at, names)

    assert bound("Is in the debate club at Yarmouk University") == StudentContext(yarmouk)
    assert bound("Has a law exam on Sunday") == StudentContext(major_id=law)
    assert bound("Studies law at Yarmouk University") == StudentContext(yarmouk, law)
    assert bound("Studied at Hashemite University before transferring") == free, "history"
    assert bound("Prefers short answers") == free
    assert bound("Prefers short answers", StudentContext(yarmouk)) == StudentContext(yarmouk)
    assert bound("The library at Yarmouk University closes at ten", at=free) == free, "no guess"


async def test_a_fact_naming_where_they_study_retires_when_they_move_and_returns_with_them(
    database: Database, student: uuid.UUID
) -> None:
    """The stale-profile fact, retired by context rather than by inference: the judge filed it
    as general, its words name the university the student is at, so it is tied there — and a
    move sets it aside without a model call or a write, while a fact about another university
    the student once attended stays with them."""
    yarmouk = await _university(database, "Yarmouk University")
    hashemite = await _university(database, "Hashemite University")
    await _studies(database, student, university=yarmouk)

    async def learn(content: str) -> UserMemory:
        async with database.session() as session:
            outcome = await lifecycle.apply(
                session,
                student,
                lifecycle.MemoryJudgement(
                    action=lifecycle.MemoryAction.ADD,
                    content=content,
                    category=MemoryCategory.PROFILE_FACT,
                    anchor=MemoryAnchor.GENERAL,
                ),
                source_turn_id=uuid.uuid4(),
                existing=(),
                context=StudentContext(university_id=yarmouk),
            )
            assert outcome.memory is not None
            session.expunge(outcome.memory)
            return outcome.memory

    club = await learn("Is in the robotics club at Yarmouk University")
    history = await learn("Studied at Hashemite University before transferring")
    assert _ids(club) == (yarmouk, None)
    assert _ids(history) == (None, None)

    await _studies(database, student, university=hashemite)
    assert await _contents(database, student) == [history.content]

    await _studies(database, student, university=yarmouk)
    assert await _contents(database, student) == sorted([club.content, history.content])


async def test_a_judges_revision_naming_where_they_study_is_tied_there(
    database: Database, student: uuid.UUID
) -> None:
    yarmouk = await _university(database, "Yarmouk University")
    await _studies(database, student, university=yarmouk)
    original = await _add(database, student, "Is in a robotics club")

    async with database.session() as session:
        stored = await session.get(UserMemory, original.id)
        assert stored is not None
        outcome = await lifecycle.apply(
            session,
            student,
            lifecycle.MemoryJudgement(
                action=lifecycle.MemoryAction.UPDATE,
                content="Leads the robotics club at Yarmouk University",
                target_id=original.id,
            ),
            source_turn_id=uuid.uuid4(),
            existing=(stored,),
            context=StudentContext(university_id=yarmouk),
        )

    assert outcome.memory is not None
    assert _ids(outcome.memory) == (yarmouk, None)


# ---------------------------------------- a vector the column cannot hold is refused ---


@pytest.mark.parametrize(
    "broken",
    [
        [0.1] * (EMBEDDING_DIMENSIONS - 1),
        [float("nan"), *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
        [float("inf"), *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
        [4e38, *[0.0] * (EMBEDDING_DIMENSIONS - 1)],
    ],
    ids=["wrong-dimensions", "nan", "infinity", "overflow"],
)
async def test_a_vector_the_column_cannot_hold_is_refused_by_name(
    database: Database, student: uuid.UUID, broken: list[float]
) -> None:
    """Problem 4, one layer over: the memory store's write boundary.

    A vector the `vector(1024)` column cannot hold is refused *before* the row is built, so a
    harness or a tool handing over a vector from its own evidence fails by name rather than as
    a pgvector error inside a transaction that then rolls back. The production callers cannot
    reach it: their vectors come through `corpus.build_embedder`, which drops an unstorable
    answer as the same degradation it already applies to a short reply.
    """
    from eulen.knowledge.corpus import UnstorableEmbeddingError

    with pytest.raises(UnstorableEmbeddingError):
        await _add(database, student, "a fact", embedding=broken)

    async with database.session() as session:
        assert (await session.execute(select(UserMemory))).scalars().all() == []


async def test_an_unstorable_vector_attached_later_is_refused_too(
    database: Database, student: uuid.UUID
) -> None:
    """`apply_embedding` is the other way a vector reaches a row — a re-embedding run — and it
    refuses the same shapes for the same reason."""
    from eulen.knowledge.corpus import UnstorableEmbeddingError

    memory = await _add(database, student, "a fact")

    async with database.session() as session:
        row = await session.get(UserMemory, memory.id)
        assert row is not None
        with pytest.raises(UnstorableEmbeddingError):
            await service.apply_embedding(
                session, row, [0.1] * (EMBEDDING_DIMENSIONS - 1), model=MODEL
            )
        assert row.embedding is None
        assert row.embedding_model is None


# ------------------------------------------- the judge's writes persist (§11.3, §24.3) ---
#
# The extraction job reads the facts it shows the judge in one session and applies the
# answer in another, after the model call: what `lifecycle.apply` is handed is a detached
# snapshot. Changing that snapshot changed nothing in the database while the memory event
# said it had, so every case below reads its snapshot in its own session, as production does.


async def _snapshot(database: Database, memory_id: uuid.UUID) -> UserMemory:
    """A fact as the extraction job holds it across the model call: read, then detached."""
    async with database.session() as session:
        stored = await session.get(UserMemory, memory_id)
        assert stored is not None
        session.expunge(stored)
        return stored


async def _stored(database: Database, memory_id: uuid.UUID) -> UserMemory | None:
    async with database.session() as session:
        found = await session.get(UserMemory, memory_id)
        if found is not None:
            session.expunge(found)
        return found


async def _judge(
    database: Database,
    student: uuid.UUID,
    judgement: lifecycle.MemoryJudgement,
    shown: UserMemory,
) -> lifecycle.Outcome:
    async with database.session() as session:
        return await lifecycle.apply(
            session,
            student,
            judgement,
            source_turn_id=uuid.uuid4(),
            existing=(shown,),
            context=StudentContext(),
        )


async def _events(database: Database, student: uuid.UUID) -> list[tuple[str, str]]:
    """The transitions owed to the event log for `student`, oldest first, as (action, actor)."""
    async with database.session() as session:
        found = await session.execute(
            select(PendingMemoryEvent.action, PendingMemoryEvent.actor)
            .where(PendingMemoryEvent.subject_user_id == student)
            .order_by(PendingMemoryEvent.occurred_at)
        )
        return [(action, actor) for action, actor in found.all()]


async def _forget_events(database: Database, student: uuid.UUID) -> None:
    """Drop what is owed so far, so a test sees only the transitions it causes."""
    async with database.session() as session:
        await session.execute(
            delete(PendingMemoryEvent).where(PendingMemoryEvent.subject_user_id == student)
        )


async def test_the_judges_update_of_a_fact_read_in_an_earlier_session_is_stored(
    database: Database, student: uuid.UUID
) -> None:
    """The defect this holds: an `UPDATE` applied to the detached snapshot committed nothing,
    and the event said `edited`."""
    original = await _add(
        database, student, "prefers examples", embedding=[0.1] * EMBEDDING_DIMENSIONS
    )
    shown = await _snapshot(database, original.id)
    await _forget_events(database, student)

    outcome = await _judge(
        database,
        student,
        lifecycle.MemoryJudgement(
            action=lifecycle.MemoryAction.UPDATE,
            content="prefers worked examples with diagrams",
            target_id=original.id,
        ),
        shown,
    )

    assert outcome.action is lifecycle.MemoryAction.UPDATE
    stored = await _stored(database, original.id)
    assert stored is not None
    assert stored.content == "prefers worked examples with diagrams"
    assert stored.embedding is None, "the vector described the old words"
    assert stored.edited_by_student_at is None, "a system revision is not the student's"
    assert await _events(database, student) == [("edited", service.ACTOR_SYSTEM)]


async def test_the_judges_supersession_of_a_fact_read_in_an_earlier_session_is_stored(
    database: Database, student: uuid.UUID
) -> None:
    original = await _add(database, student, "preparing for the March exam")
    shown = await _snapshot(database, original.id)
    await _forget_events(database, student)

    outcome = await _judge(
        database,
        student,
        lifecycle.MemoryJudgement(action=lifecycle.MemoryAction.DELETE, target_id=original.id),
        shown,
    )

    assert outcome.action is lifecycle.MemoryAction.DELETE
    stored = await _stored(database, original.id)
    assert stored is not None and stored.status is MemoryStatus.SUPERSEDED
    assert [action for action, _ in await _events(database, student)] == ["superseded"]
    assert await _contents(database, student) == []


async def test_a_fact_the_student_deleted_during_the_call_is_not_brought_back(
    database: Database, student: uuid.UUID
) -> None:
    original = await _add(database, student, "prefers examples")
    shown = await _snapshot(database, original.id)
    async with database.session() as session:
        current = await service.locked(session, student, original.id)
        assert current is not None
        await service.delete(session, current)
    await _forget_events(database, student)

    for judgement in (
        lifecycle.MemoryJudgement(
            action=lifecycle.MemoryAction.UPDATE, content="prefers diagrams", target_id=original.id
        ),
        lifecycle.MemoryJudgement(action=lifecycle.MemoryAction.DELETE, target_id=original.id),
    ):
        outcome = await _judge(database, student, judgement, shown)
        assert outcome.action is lifecycle.MemoryAction.NOOP

    assert await _stored(database, original.id) is None
    assert await _events(database, student) == []


async def test_a_fact_the_student_corrected_during_the_call_keeps_the_students_words(
    database: Database, student: uuid.UUID
) -> None:
    """The judge's proposal was about words that are no longer there; a system revision
    over the student's correction would undo it."""
    original = await _add(database, student, "prefers examples")
    shown = await _snapshot(database, original.id)
    async with database.session() as session:
        current = await service.locked(session, student, original.id)
        assert current is not None
        await service.edit(session, current, content="prefers proofs")

    outcome = await _judge(
        database,
        student,
        lifecycle.MemoryJudgement(
            action=lifecycle.MemoryAction.UPDATE, content="prefers diagrams", target_id=original.id
        ),
        shown,
    )

    assert outcome.action is lifecycle.MemoryAction.NOOP
    stored = await _stored(database, original.id)
    assert stored is not None and stored.content == "prefers proofs"


async def test_a_fact_already_superseded_is_not_revised_back_into_use(
    database: Database, student: uuid.UUID
) -> None:
    original = await _add(database, student, "works at the bookshop")
    shown = await _snapshot(database, original.id)
    async with database.session() as session:
        current = await service.locked(session, student, original.id)
        assert current is not None
        await service.supersede(session, current)

    outcome = await _judge(
        database,
        student,
        lifecycle.MemoryJudgement(
            action=lifecycle.MemoryAction.UPDATE,
            content="works at the library",
            target_id=original.id,
        ),
        shown,
    )

    assert outcome.action is lifecycle.MemoryAction.NOOP
    stored = await _stored(database, original.id)
    assert stored is not None
    assert (stored.status, stored.content) == (MemoryStatus.SUPERSEDED, "works at the bookshop")


async def test_the_judge_waits_for_a_students_edit_in_flight_and_then_defers_to_it(
    database: Database, student: uuid.UUID
) -> None:
    """Concurrency rather than sequence: the panel holds the row while it edits, the judge
    blocks on that lock instead of interleaving, and then finds the fact changed."""
    original = await _add(database, student, "prefers examples")
    shown = await _snapshot(database, original.id)

    async with database.session() as panel:
        current = await service.locked(panel, student, original.id)
        assert current is not None
        await service.edit(panel, current, content="prefers proofs")
        judged = asyncio.create_task(
            _judge(
                database,
                student,
                lifecycle.MemoryJudgement(
                    action=lifecycle.MemoryAction.UPDATE,
                    content="prefers diagrams",
                    target_id=original.id,
                ),
                shown,
            )
        )
        await until_waiting_on_a_lock(database)

    assert (await judged).action is lifecycle.MemoryAction.NOOP
    stored = await _stored(database, original.id)
    assert stored is not None and stored.content == "prefers proofs"


async def test_a_fact_another_student_holds_cannot_be_locked_by_its_id(
    database: Database, student: uuid.UUID
) -> None:
    """The tenant filter is in the query (§32.21), on the write path as on the read."""
    theirs = await _add(database, student, "prefers examples")

    async with database.session() as session:
        assert await service.locked(session, uuid.uuid4(), theirs.id) is None


# ------------------------------------------- events report only what committed (§11.6) ---


async def test_a_memory_event_is_owed_by_the_transaction_that_made_the_change(
    database: Database, student: uuid.UUID
) -> None:
    """Recorded beside the change and visible only with it: another session sees neither
    until the commit, and then both."""
    await _forget_events(database, student)

    async with database.session() as session:
        await service.add(
            session,
            student,
            content="prefers examples",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
        )
        await session.flush()
        assert await _events(database, student) == [], "uncommitted, so owed to nobody yet"

    assert await _events(database, student) == [("created", service.ACTOR_STUDENT)]


async def test_a_change_that_rolls_back_owes_nothing(
    database: Database, student: uuid.UUID
) -> None:
    """The sink is append-only and outside the transaction: an event sent before the commit
    stood even when the change it described did not. The row goes with the change."""
    original = await _add(database, student, "prefers examples")
    await _forget_events(database, student)

    with pytest.raises(RuntimeError):
        async with database.session() as session:
            current = await service.locked(session, student, original.id)
            assert current is not None
            await service.edit(session, current, content="prefers diagrams")
            await service.supersede(session, current)
            raise RuntimeError("the request failed after the change was made")

    assert await _events(database, student) == []
    stored = await _stored(database, original.id)
    assert stored is not None
    assert (stored.content, stored.status) == ("prefers examples", MemoryStatus.ACTIVE)


async def test_a_memory_write_sends_nothing_while_it_holds_the_students_lock(
    database: Database, student: uuid.UUID
) -> None:
    """The defect this holds: `add` takes the account lock and then made an HTTP call to the
    sink, so admission for this student waited on Tinybird. A write now only records; with a
    configured, registered sink, nothing reaches it from any session, opened by the database
    or not."""
    sent: list[str] = []

    def capture(request: httpx2.Request) -> httpx2.Response:
        sent.append(str(request.url))
        return httpx2.Response(200, json={})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(capture))
    sink = streams.TinybirdStream(
        client, api_url="https://tinybird.example", token="t", datasource="memory"
    )
    streams.register_streams(streams.AnalyticsStreams(memory=sink, retrieval=sink, usage=sink))
    try:
        await _forget_events(database, student)
        async with database.session() as session:
            memory = await service.add(
                session,
                student,
                content="prefers examples",
                category=MemoryCategory.PREFERENCE,
                source_turn_id=None,
            )
        async with AsyncSession(database.engine) as session:
            current = await service.locked(session, student, memory.id)
            assert current is not None
            await service.delete(session, current)
            await session.commit()
    finally:
        streams.register_streams(None)
        await client.aclose()

    assert sent == []
    assert await _events(database, student) == [
        ("created", service.ACTOR_STUDENT),
        ("deleted", service.ACTOR_STUDENT),
    ]


async def test_a_vector_arriving_during_the_call_does_not_void_the_judgement(
    database: Database, student: uuid.UUID
) -> None:
    """An embedding written meanwhile moves `updated_at` and changes nothing the judge read,
    so it is not a reason to drop a correct update."""
    original = await _add(database, student, "works at the bookshop", learned_from=uuid.uuid4())
    shown = await _snapshot(database, original.id)
    async with database.session() as session:
        current = await service.locked(session, student, original.id)
        assert current is not None
        await service.apply_embedding(session, current, [0.1] * EMBEDDING_DIMENSIONS, model=MODEL)

    outcome = await _judge(
        database,
        student,
        lifecycle.MemoryJudgement(
            action=lifecycle.MemoryAction.UPDATE,
            content="works at the library",
            target_id=original.id,
        ),
        shown,
    )

    assert outcome.action is lifecycle.MemoryAction.UPDATE
    stored = await _stored(database, original.id)
    assert stored is not None and stored.content == "works at the library"


# ------------------------------------------- one message, several facts (D13) ---


async def test_one_message_changes_every_fact_it_states(
    database: Database, student: uuid.UUID
) -> None:
    """A decision, a correction and something finished, said at once: the single-answer judge
    kept the first and lost the rest."""
    plan = await _add(
        database, student, "plans to write on water policy", learned_from=uuid.uuid4()
    )
    draft = await _add(database, student, "is partway through chapter 2", learned_from=uuid.uuid4())
    shown = [await _snapshot(database, plan.id), await _snapshot(database, draft.id)]

    async with database.session() as session:
        outcomes = await lifecycle.apply_all(
            session,
            student,
            lifecycle.MemoryJudgements(
                operations=[
                    lifecycle.MemoryJudgement(
                        action=lifecycle.MemoryAction.ADD,
                        content="decided against interviews and uses survey data instead",
                    ),
                    lifecycle.MemoryJudgement(
                        action=lifecycle.MemoryAction.UPDATE,
                        content="plans to write on soil erosion",
                        target_id=plan.id,
                    ),
                    lifecycle.MemoryJudgement(
                        action=lifecycle.MemoryAction.DELETE, target_id=draft.id
                    ),
                ]
            ),
            source_turn_id=uuid.uuid4(),
            existing=shown,
            context=StudentContext(),
        )

    assert lifecycle.summary(outcomes) == "add+update+delete"
    assert await _contents(database, student) == sorted(
        [
            "decided against interviews and uses survey data instead",
            "plans to write on soil erosion",
        ]
    )
    retired = await _stored(database, draft.id)
    assert retired is not None and retired.status is MemoryStatus.SUPERSEDED


async def test_an_answer_with_nothing_to_do_is_one_noop(
    database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        outcomes = await lifecycle.apply_all(
            session,
            student,
            lifecycle.MemoryJudgements(
                operations=[lifecycle.MemoryJudgement(action=lifecycle.MemoryAction.NOOP)]
            ),
            source_turn_id=uuid.uuid4(),
            existing=(),
            context=StudentContext(),
        )

    assert [outcome.action for outcome in outcomes] == [lifecycle.MemoryAction.NOOP]
    assert await _contents(database, student) == []


async def test_an_operation_that_cannot_be_carried_out_leaves_the_others_standing(
    database: Database, student: uuid.UUID
) -> None:
    """An update naming a fact the judge was not shown is a no-op, as it always was; it does not
    take the message's other fact with it."""
    async with database.session() as session:
        outcomes = await lifecycle.apply_all(
            session,
            student,
            lifecycle.MemoryJudgements(
                operations=[
                    lifecycle.MemoryJudgement(
                        action=lifecycle.MemoryAction.UPDATE,
                        content="works at the library",
                        target_id=uuid.uuid4(),
                    ),
                    lifecycle.MemoryJudgement(
                        action=lifecycle.MemoryAction.ADD, content="studies best before noon"
                    ),
                ]
            ),
            source_turn_id=uuid.uuid4(),
            existing=(),
            context=StudentContext(),
        )

    assert lifecycle.summary(outcomes) == "add"
    assert await _contents(database, student) == ["studies best before noon"]
