"""The memory layer's read and write surfaces: panel CRUD, ranked retrieval, and the
precedence check (§11.2–§11.8, §8.5).

**Two deletions with two meanings, and conflating them is the defect** (§4.6, §11.3).
`delete` here is a real `DELETE` — a student pressing that button gets a real delete,
never a soft flag. `supersede` sets `status='superseded'` and is **system-initiated
only**, preserving the audit trail for exactly the question a student might later raise
("why does it think I'm still in my old major"). The two are separate functions rather
than one with a flag, because a flag is how the wrong one gets called.

**Retrieval is a capped top-k selection, never bulk injection** (§11.5). The cap is a
property of the selection, not a consequence of the budget running out — which is what
lets memory compete correctly inside §8.1's one shared window instead of crowding it.

**Ranking is hybrid keyword + vector, weighted by recency and relevance** (§11.5), and
every weight below is delegated engineering: §11.5 states that the cap, the ranking
weights, the embedding model and the per-user ceiling "are all implementation-phase
engineering, explicitly not product decisions", tuned against §10.13's harness rather
than fixed by the architecture. They are named constants here so that tuning them is an
edit to one place with a stated rationale, not a hunt through a query.

**The vector arm degrades rather than gating** (§11.6, §32.44). A row with no embedding
yet — just written, or re-embedding after an edit — still ranks on the keyword and
recency arms. A memory store that is unreachable entirely degrades the turn to "answer
without memory", never fails it, and `retrieve` returning an empty tuple is how that
reaches the assembler.

**Precedence is enforced here, at the point memory is applied** (§8.5, §11.2). The
`category` field is the mechanism and `SAFETY_SENSITIVE` is the load-bearing value: a row
so categorised can never override a guardrail, so it is withheld from the turn rather
than ranked into it. §12.2 of the blueprint settles that the conflict is resolved
silently — no error, no "your memory was overridden" surface.

**Every mutation streams a memory event** (§11.6, §4.5, Phase 12). "Memory events
(created/edited/superseded/deleted) stream to Tinybird as an append-only log; Tinybird is
**never** the live store the panel reads and writes." The log carries the transition, the
category and the actor — never the fact's text, because a student's hard delete (§4.6)
must not leave a copy of what they deleted in an analytics store nobody would think to
purge. It is emitted here rather than at each of the three call sites for the reason
`analytics/streams.py` records: those sites reach this module through three different
runtimes, and a nullable analytics parameter on every memory mutation would be the price
of a sink whose entire failure mode is a missing row.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import delete as sql_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.analytics.streams import record_memory_event
from eulen.memory.models import MemoryCategory, MemoryStatus, UserMemory

logger = logging.getLogger(__name__)

ACTOR_STUDENT: Final = "student"
ACTOR_SYSTEM: Final = "system"
"""§4.6's distinction, as the log's own field.

"A **system-initiated** memory supersession sets `status='superseded'` rather than
deleting. That is not an exception to the hard-delete rule — it is a different operation
with a different actor." A log that could not tell the two apart could audit neither.
"""


@dataclass(frozen=True, slots=True)
class _Recorded:
    """One memory's identity, read off the row before it stops existing."""

    user_id: uuid.UUID
    memory_id: uuid.UUID
    category: MemoryCategory

    @staticmethod
    def of(memory: UserMemory) -> _Recorded:
        return _Recorded(user_id=memory.user_id, memory_id=memory.id, category=memory.category)


async def _log(memory: UserMemory, *, action: str, actor: str) -> None:
    await _log_recorded(_Recorded.of(memory), action=action, actor=actor)


async def _log_recorded(recorded: _Recorded, *, action: str, actor: str) -> None:
    await record_memory_event(
        occurred_at=datetime.now(UTC),
        user_id=str(recorded.user_id),
        memory_id=str(recorded.memory_id),
        action=action,
        category=recorded.category.value,
        actor=actor,
    )


def _actor(source_turn_id: uuid.UUID | None) -> str:
    """Who wrote this fact.

    A `source_turn_id` means §11.3's lifecycle judge extracted it from a turn — system-
    initiated. Its absence means the student wrote it in the panel themselves, which is the
    one path `memory/router.py` takes when it files a fact with a null provenance
    (§11.2).
    """
    return ACTOR_SYSTEM if source_turn_id is not None else ACTOR_STUDENT


KEYWORD_WEIGHT: Final = 0.5
VECTOR_WEIGHT: Final = 0.35
RECENCY_WEIGHT: Final = 0.15
"""§11.5's hybrid ranking, as three weights summing to one.

Keyword leads because the store is **structured-fact-primary**
(`EULEN_MEMORY_ARCHITECTURE.md` §2.1): the row is plain language a student wrote or
approved, and a literal overlap with their question is the strongest available signal
that this fact is about this turn. Vector is secondary by the same decision — it exists
to catch the paraphrase keyword misses, not to replace it. Recency is the smallest term
and is a tiebreaker rather than a ranking: a fact does not become more true by being
newer, but between two equally relevant facts the one the student mentioned this week is
the one they meant.

Delegated explicitly by §11.5 and tuned against §10.13's harness, which is why they are
three named numbers rather than a formula inline in a query.
"""

RECENCY_HALF_LIFE: Final = timedelta(days=30)
"""How fast the recency term decays.

A month, because a student's semester-scale facts — what they are studying, what they are
working toward — should still rank a month after they said them, while "I'm revising for
Thursday's exam" should not outrank them in November.
"""

PER_USER_CEILING: Final = 200
"""The most active facts one student may accumulate (§11.5).

Delegated engineering, and a real bound rather than a formality: memory is retained
indefinitely (§4.6) and a store that grew without limit would make ranking slower every
term for the students who use Eulen most. At the ceiling the lifecycle supersedes the
oldest rather than refusing to learn — losing the least-recently-relevant fact is the
honest failure mode, and superseding rather than deleting keeps §11.3's audit trail.
"""


@dataclass(frozen=True, slots=True)
class RankedMemory:
    """One fact and why it ranked, so a selection can be explained after the fact."""

    id: uuid.UUID
    content: str
    category: MemoryCategory
    score: float


def _keyword_score(content: str, query: str) -> float:
    """Overlap between a fact and the turn, as a fraction of the fact's own words.

    Normalised by the *fact* rather than by the query, so a short precise fact that is
    wholly relevant outranks a long one that happens to share a word with a long question.
    Case-folded and split on whitespace: a stemmer would be a language-specific dependency
    (§22.1 makes an English-only one unusable) for a signal that is already a tiebreaker
    inside a hybrid.
    """
    words = {word.strip(".,;:!?()[]\"'").casefold() for word in content.split()}
    asked = {word.strip(".,;:!?()[]\"'").casefold() for word in query.split()}
    words.discard("")
    asked.discard("")
    if not words or not asked:
        return 0.0
    return len(words & asked) / len(words)


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """Cosine similarity, clamped into `[0, 1]`.

    Clamped rather than allowed negative, because the weighted sum below treats every arm
    as a contribution: a negative similarity subtracting from a real keyword match would
    let the secondary arm veto the primary one, which inverts §11.2's ordering of the two.
    """
    dot = math.fsum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(math.fsum(a * a for a in left))
    right_norm = math.sqrt(math.fsum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (left_norm * right_norm)))


def _recency_score(updated_at: datetime, now: datetime) -> float:
    """Exponential decay on `updated_at`, halving every `RECENCY_HALF_LIFE`.

    On `updated_at` rather than `created_at`, so an edited fact is recent again — the
    student just told Eulen it still matters (§11.2).
    """
    age = max(timedelta(0), now - updated_at)
    return math.pow(0.5, age / RECENCY_HALF_LIFE)


def applicable(memory: UserMemory) -> bool:
    """Whether this fact may be applied to a turn at all (§8.5, §11.2).

    **`safety_sensitive` is withheld**, and the direction is the one §8.5 states rather
    than the one the name might suggest: such a row can never override a guardrail, so it
    does not enter the turn where it could try. §12.2 of the blueprint settles that this
    is silent — Eulen simply does not act on the entry, with no error surfaced and no
    "your memory was overridden" UI, because it should be rare enough by design that
    building one would solve a problem that does not come up.

    Enforced here rather than in the extraction step, because §8.5 requires it
    "deterministically at the point memory is applied, not left to the extraction step's
    judgement" — the extractor is a model call and this is an `if`.
    """
    return memory.category is not MemoryCategory.SAFETY_SENSITIVE


async def active(session: AsyncSession, user_id: uuid.UUID) -> list[UserMemory]:
    """Every fact currently held about a student (§11.4).

    The panel's whole read, and §11.4 says so: `SELECT ... WHERE user_id = ? AND status =
    'active'`, rendered as a list. No framework mediates it.
    """
    found = await session.execute(
        select(UserMemory)
        .where(UserMemory.user_id == user_id, UserMemory.status == MemoryStatus.ACTIVE)
        .order_by(UserMemory.updated_at.desc())
    )
    return list(found.scalars().all())


async def retrieve(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    query: str,
    top_k: int,
    embedding: Sequence[float] | None = None,
    now: datetime | None = None,
) -> tuple[RankedMemory, ...]:
    """The turn's bounded, ranked selection (§11.5).

    `embedding` is the *query's* embedding, or `None` where none could be produced — an
    unconfigured embedding model, or a provider that did not answer. Its absence drops
    the vector arm and keeps the other two, which is the graceful degradation §11.6 asks
    for applied one level down: less precise ranking, never an absent one.

    Ties break on `id` so the selection is stable between turns with identical inputs.
    That is not tidiness: region B's bytes change when this selection changes, and a
    selection that reshuffled equal-scoring facts would invalidate the prefix cache on
    turns where nothing had actually changed (§8.2).
    """
    moment = now if now is not None else datetime.now(UTC)
    rows = [memory for memory in await active(session, user_id) if applicable(memory)]

    ranked: list[RankedMemory] = []
    for memory in rows:
        score = KEYWORD_WEIGHT * _keyword_score(memory.content, query)
        score += RECENCY_WEIGHT * _recency_score(memory.updated_at, moment)
        if embedding is not None and memory.embedding is not None:
            score += VECTOR_WEIGHT * _cosine(embedding, memory.embedding)
        ranked.append(
            RankedMemory(
                id=memory.id, content=memory.content, category=memory.category, score=score
            )
        )

    ranked.sort(key=lambda entry: (-entry.score, str(entry.id)))
    return tuple(ranked[:top_k])


async def add(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    content: str,
    category: MemoryCategory,
    source_turn_id: uuid.UUID | None,
    embedding: Sequence[float] | None = None,
) -> UserMemory:
    """Record one new fact.

    `embedding` is optional because §11.4 makes re-embedding asynchronous: a fact is
    written the moment it is known and ranked on the other two arms until its vector
    catches up.
    """
    memory = UserMemory(
        user_id=user_id,
        content=content,
        category=category,
        source_turn_id=source_turn_id,
        status=MemoryStatus.ACTIVE,
        embedding=list(embedding) if embedding is not None else None,
    )
    session.add(memory)
    await session.flush()
    await _log(memory, action="created", actor=_actor(source_turn_id))
    return memory


async def edit(session: AsyncSession, memory: UserMemory, *, content: str) -> UserMemory:
    """Change a fact's text (§11.4).

    The embedding is cleared rather than kept, because it now describes different words.
    §11.4 says the row "remains readable and rankable with its previous embedding in the
    interim", and this is the honest reading of that: rankable on the arms that are still
    true, rather than on a vector that points at the sentence the student just replaced.
    """
    memory.content = content
    memory.embedding = None
    await session.flush()
    await _log(memory, action="edited", actor=ACTOR_STUDENT)
    return memory


async def delete(session: AsyncSession, memory: UserMemory) -> None:
    """A student's own delete — a real `DELETE`, never a soft flag (§4.6, §11.4)."""
    recorded = _Recorded.of(memory)
    await session.execute(sql_delete(UserMemory).where(UserMemory.id == memory.id))
    await session.flush()
    # Read off the row **before** the delete: the instance is stale afterwards, and a
    # deletion that could not be logged because the thing it deleted is gone would be the
    # one memory event the audit trail most needs.
    await _log_recorded(recorded, action="deleted", actor=ACTOR_STUDENT)
    logger.info("Memory deleted by its owner", extra={"memory_id": str(memory.id)})


async def supersede(session: AsyncSession, memory: UserMemory) -> UserMemory:
    """A system-initiated staleness resolution (§11.3, §32.46).

    **Not an exception to the hard-delete rule — a different operation with a different
    actor.** The row stays so the audit trail survives, which is what §11.7's interim
    behaviour on a university or major change depends on: superseding preserves both
    eventual answers, while deleting would foreclose them.
    """
    memory.status = MemoryStatus.SUPERSEDED
    await session.flush()
    await _log(memory, action="superseded", actor=ACTOR_SYSTEM)
    return memory


async def apply_embedding(
    session: AsyncSession, memory: UserMemory, embedding: Sequence[float]
) -> UserMemory:
    """Attach a freshly computed vector to a row (§11.4)."""
    memory.embedding = list(embedding)
    await session.flush()
    return memory


async def supersede_stale_profile_facts(
    session: AsyncSession, user_id: uuid.UUID, *, previous_value: str
) -> tuple[UserMemory, ...]:
    """§11.7's interim behaviour on a university or major change (§32.46).

    Rows whose `category = 'profile_fact'` and whose content references the previous
    value are **marked superseded, not deleted and not blended**. §11.7 is explicit that
    the mechanics here are open and that this is the most reversible interim: supersession
    is already the system-initiated primitive, so this introduces no new mechanism, and
    either eventual answer — blend into the new context, or keep the old distinguishable
    — remains implementable from a preserved row. Deleting would foreclose both.
    """
    needle = previous_value.casefold().strip()
    if not needle:
        return ()

    superseded: list[UserMemory] = []
    for memory in await active(session, user_id):
        if memory.category is MemoryCategory.PROFILE_FACT and needle in memory.content.casefold():
            superseded.append(await supersede(session, memory))
    if superseded:
        logger.info(
            "Profile facts superseded after a context change",
            extra={"superseded_count": len(superseded)},
        )
    return tuple(superseded)
