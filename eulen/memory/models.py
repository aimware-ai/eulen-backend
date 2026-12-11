"""`user_memories` — one table, exactly as `EULEN_MEMORY_ARCHITECTURE.md` §2.1 specifies
(§11.2).

**Structured-fact-primary, vector-secondary.** Five independent research passes converged
on the same shape, and the reason is the editable panel: no production system that lets a
user edit their memory represents it as raw embeddings, because a continuous similarity
space has no natural unit to enumerate as "the eight things I remember about you". So the
record of truth is a row of plain language with an id, and the embedding is a **ranking
aid on that row** — never the record itself.

**The embedding lives on the row here, unlike corpus chunks** (§4.2 separates those into
`corpus_chunk_embeddings`). §11.2 gives the reason: memory rows are few per user and the
panel reads them whole, so splitting would add a join to the simplest query in the layer
for no benefit. Re-embedding a corpus is a bulk operation over millions of rows;
re-embedding a student's memories is a handful of updates.

**`category` is the precedence field, and it is the gap every evaluated system shares**
(§8.5, `EULEN_MEMORY_ARCHITECTURE.md` §2.4). Mem0, Zep, TencentDB, LangChain and
LlamaIndex all treat memory conflict as a factual-consistency problem; none encodes a
*policy* precedence. Eulen's is checked deterministically at the point memory is applied
to a turn, so a `safety_sensitive` row can never override a guardrail however the
extraction step reasoned about it.

**Two deletions, two meanings** (§4.6, §11.3). A student pressing delete in the panel gets
a real `DELETE` — never a soft flag. A *system*-initiated staleness resolution sets
`status='superseded'`, which preserves the audit trail for exactly the question a student
might later raise ("why does it think I'm still in my old major"). That is not an
exception to the hard-delete rule; it is a different operation with a different actor, and
the enum exists to keep them distinguishable.

**A third state that is neither: a fact that holds, but not here** (§11.7, §32.46). A fact
about a student's Statics section is true of them for as long as they study that, and
false to apply to them once they study something else — without ever having been wrong.
So it is not superseded (nothing about it stopped being true) and not deleted (it is still
theirs, and they may come back). Each fact instead carries the university and major it was
learned under, and whether it applies is computed from the student's profile at the moment
it is read (`service.holds`), the way dormancy is everywhere else in this backend (§32.58).
A change of university or major therefore writes nothing to this table, and changing back
restores exactly what was there.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, ForeignKeyConstraint, Index, func, text
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UserScopedMixin, native_enum

MAX_FACT_LENGTH: Final = 500
"""The most characters one remembered fact may hold, whoever wrote it (§11.5).

The panel has always capped a student's own entry at this; the extraction judge's did not,
so the per-user ceiling bounded how many facts there could be and nothing bounded how large.
One constant for both keeps the bound a property of the store rather than of a route."""

EMBEDDING_DIMENSIONS: Final = 1024
"""The dimensionality of `user_memories.embedding` (§11.2's `vector(N)`, §32.14).

**1024, and the number is a schema commitment rather than a preference**: a `vector(N)`
column fixes N at migration time, so changing it later is a migration plus a re-embedding
of every row. §32.14 caps it at 2000.

Decided by B6 (`eval/launch/memory_parameters.json`, `decisions.embedding`): the configured
model is `Qwen/Qwen3-Embedding-0.6B`, called with plain text on both sides, whose native
output is 1024. §22.1 makes an English-only embedding unusable by definition, and every
multilingual candidate the provisioned inference account serves — `BAAI/bge-m3`,
`intfloat/multilingual-e5-large`, `Qwen/Qwen3-Embedding-0.6B` — returns 1024, so the switch
from bge-m3 was a configuration change (§30.3) and a re-embedding (`memory.reembed`),
not a migration.
"""


class MemoryCategory(StrEnum):
    """§11.2's `category` — the precedence field (§8.5).

    Three values, and the third is the load-bearing one. `safety_sensitive` marks a fact
    whose *subject matter* touches a guardrail; it does not mark a fact that outranks one.
    §8.5 is explicit and the direction is the opposite of what the name might suggest: a
    `safety_sensitive` row can never override a guardrail, regardless of how it was
    extracted.
    """

    PREFERENCE = "preference"
    """Something the student wants — how they like answers shaped, what they are working
    on. Outranks default behaviour and nothing else (§8.5)."""

    PROFILE_FACT = "profile_fact"
    """Something true about the student — a habit, a strength, where they live, what they
    did before. Their university and major are not this: the profile holds those, and
    memory never restates them (§11.7)."""

    SAFETY_SENSITIVE = "safety_sensitive"
    """A fact adjacent to a guardrail. **Never acted on where it would conflict with
    one**, and the conflict is resolved silently — §12.2 of the blueprint settles that no
    "your memory was overridden" surface exists, because it should be rare by design."""


class MemoryStatus(StrEnum):
    """Whether a fact still applies (§11.3)."""

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    """Set by the system, never by the student, and never in place of their delete."""


class MemoryAnchor(StrEnum):
    """What a fact depends on: the academic context it was learned under (§11.7).

    Four values, because a student's context has two independent axes and a fact can depend
    on either, both or neither. It is a *vocabulary*, not a stored column: what is stored is
    the pair of ids (`UserMemory.university_id`, `major_id`), and `of` derives this from them,
    so the two can never disagree. Its values are the words the extraction judge is asked
    for and the panel API accepts.
    """

    GENERAL = "general"
    """True wherever and whatever the student studies — how they like answers shaped, how
    they study, where they live, what they did before. Applies in every context."""

    UNIVERSITY = "university"
    """About their university itself — its campus, rules, staff. Applies while they are
    at that university, whatever they study there."""

    MAJOR = "major"
    """About their field of study. Applies while they study that major, wherever."""

    UNIVERSITY_AND_MAJOR = "university_and_major"
    """About their programme at that university — its courses, instructors, coursework.
    Applies only while both are unchanged."""

    @property
    def ties_university(self) -> bool:
        return self in (MemoryAnchor.UNIVERSITY, MemoryAnchor.UNIVERSITY_AND_MAJOR)

    @property
    def ties_major(self) -> bool:
        return self in (MemoryAnchor.MAJOR, MemoryAnchor.UNIVERSITY_AND_MAJOR)

    @staticmethod
    def of(university_id: uuid.UUID | None, major_id: uuid.UUID | None) -> MemoryAnchor:
        """The anchor a stored pair of ids expresses."""
        if university_id is not None and major_id is not None:
            return MemoryAnchor.UNIVERSITY_AND_MAJOR
        if university_id is not None:
            return MemoryAnchor.UNIVERSITY
        if major_id is not None:
            return MemoryAnchor.MAJOR
        return MemoryAnchor.GENERAL


@dataclass(frozen=True, slots=True)
class StudentContext:
    """Where a student is studying now: the two profile ids a fact can be anchored to.

    The same two ids `Silo` scopes retrieval by (§10.5), so memory and grounded retrieval
    follow the profile by one mechanism and cannot disagree about which context is current.
    Either may be absent — every profile field is independently optional (§5.4).
    """

    university_id: uuid.UUID | None = None
    major_id: uuid.UUID | None = None


class UserMemory(Base, UserScopedMixin):
    """§11.2's `user_memories`: one plain-language fact about one student."""

    __tablename__ = "user_memories"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_memories_user_id_users"),
        ForeignKeyConstraint(
            ["university_id"],
            ["universities.id"],
            name="fk_user_memories_university_id_universities",
        ),
        ForeignKeyConstraint(["major_id"], ["majors.id"], name="fk_user_memories_major_id_majors"),
        # The panel and the per-turn retrieval both read "this student's active facts",
        # which is the only query shape this table has (§11.4, §11.5).
        Index("ix_user_memories_user_id_status", "user_id", "status"),
        # The lifecycle claims work per turn and asserts it has not already run (§11.3).
        Index("ix_user_memories_source_turn_id", "source_turn_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    content: Mapped[str] = mapped_column(nullable=False)
    """One fact, in plain language, in the first person the panel renders it in.

    Plain text rather than structured fields, because the panel shows it to the student
    verbatim (`EULEN_UX_BLUEPRINT.md` §6.6) and anything they cannot read and correct is
    not editable memory in the sense the product promised.
    """

    category: Mapped[MemoryCategory] = mapped_column(
        native_enum(MemoryCategory, "memory_category"), nullable=False
    )

    source_turn_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The message that produced this fact, or null where the student wrote it themselves.

    Provenance, and §11.8's boundary made visible: a row whose source is a message is a
    row extracted from *the student's own authored turn*. Externally fetched content is
    never a candidate, so no row here can ever point at one.

    Deliberately not a foreign key. A memory outlives the turn that produced it — threads
    are retained indefinitely (§4.6), but a fact must not become undeletable because its
    provenance is enforced by a constraint, and a student's memory is theirs rather than
    the message's dependent.
    """

    status: Mapped[MemoryStatus] = mapped_column(
        native_enum(MemoryStatus, "memory_status"), nullable=False
    )

    university_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    major_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The university and the major this fact is anchored to, or null for neither (§11.7).

    **Null means "does not depend on it", never "unknown".** A fact anchored to a university
    applies only while the student's profile names that same university; a null axis
    applies whatever the profile says, so a row with both null — every row written before
    anchors existed, every preference — behaves exactly as it always did.

    **Ids, not names**, for the reason `Silo` holds ids: a name is spelled three ways in two
    scripts, and `ReferenceResolver` exists so that all of them reach one row. Comparing ids
    is what makes "Jordan University of Science and Technology" and "جامعة العلوم والتكنولوجيا
    الأردنية" the same context without this module knowing either.

    **Written once, from the profile as it stands when the fact is learned or the student
    says otherwise** — never rewritten when the profile changes. That is the property that
    makes a change of university or major a read-side event only: nothing here is mutated,
    so changing back restores exactly what was there, and a mistaken edit costs nothing.

    Foreign keys with no cascade: a reference entity is never deleted (§4.2), and a fact
    whose anchor silently became null would turn a specific fact into a universal one.
    """

    edited_by_student_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student last corrected this fact or changed what it depends on, or null if
    they never have (§11.5).

    What makes a fact the student has touched theirs. A fact they wrote has no
    `source_turn_id`; a fact Eulen learned and they then rewrote, or freed from a context
    they had left, has one and this. Together they draw the line the ceiling honours: when
    the store is full the extraction judge may supersede a fact **only if the system wrote
    it and the student never touched it** (`service.evictable`). A student's own words, and
    anything they took the trouble to correct, are never given up to make room for something
    Eulen inferred.

    Set by the student's edits only — the judge revising its own fact leaves it null.
    """

    standing: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    """Whether this fact says how the student wants every answer shaped (§11.5, B6).

    A standing fact is included in every turn's memory — up to `service.STANDING_LIMIT`, the
    most recently updated first — instead of competing in the ranked selection, because
    relevance cannot find a fact like "always show the units" once a store has grown: it is
    about every question and so matches none in particular. Set by the extraction judge when
    it learns such a preference and by the student in the panel.
    """

    reviewed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the store's consolidation last read this fact as it now reads, or null if it never
    has (§11.3, `memory.consolidation`).

    What makes a review due, and so what keeps it rare: a review reads every fact that applies,
    which is worth one call only once enough facts are new to it, or once the oldest reading is
    old enough for something dated to have passed. Cleared when the words change (`service.edit`),
    because a reading of words that are no longer there says nothing about the ones that are.
    Bookkeeping, like a vector landing: setting it never moves `updated_at`.
    """

    embedding_model: Mapped[str | None] = mapped_column(default=None)
    """The model that produced `embedding`, or null where it is unknown (§32.14).

    Two vectors of the same dimension from two models are not interchangeable, so retrieval
    ranks a fact by its vector only when the turn's query was embedded by the same model. A
    change of `EMBEDDING_MODEL` therefore degrades a fact to its keyword and recency arms
    rather than ranking it by a meaningless cosine, until `memory.reembed` gives it a vector
    from the configured model.
    """

    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIMENSIONS), default=None
    )
    """The `content` field embedded — **secondary ranking only, never the record of
    truth** (§11.2).

    Nullable, and that is the whole reliability story of this column. A fact is written
    the moment it is known and embedded afterwards; an edit re-embeds asynchronously and
    clears the vector in the meantime (§11.4), because a vector belongs to the words that
    produced it. A null here means the vector arm cannot rank this row yet, which degrades
    the ranking rather than hiding the fact — the same posture §11.6 takes toward the
    store being unreachable entirely.
    """

    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    """When the fact last changed (§11.2) — what it says, what it depends on, or whether it
    shapes every answer.

    Read by §11.5's recency weighting, by the standing slot's "most recently updated first"
    and by `service.make_room`'s choice of what to give up, so it tracks the fact rather than
    the row: an edited memory is recent again, which is correct — the student (or the judge,
    hearing them) just said the fact still matters. **Set by `service.edit` and by nothing
    else**, deliberately without an `onupdate`: a vector arriving for unchanged words
    (`service.apply_embedding`, a re-embedding pass) or a system supersession is bookkeeping
    on the row, and stamping it would make an untouched fact look newly said — ranking it up,
    keeping it in the standing slot, and sparing it from eviction ahead of facts the student
    really did restate.
    """
