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
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Final

from pgvector.sqlalchemy import Vector
from sqlalchemy import Enum, ForeignKeyConstraint, Index, func
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UserScopedMixin

EMBEDDING_DIMENSIONS: Final = 1024
"""The dimensionality of `user_memories.embedding` (§11.2's `vector(N)`, §32.14).

**1024, and the number is a schema commitment rather than a preference**: a `vector(N)`
column fixes N at migration time, so changing it later is a migration plus a re-embedding
of every row. §11.5 delegates the choice to implementation explicitly — "the embedding
model and its dimensionality ... are implementation-phase engineering, explicitly not
product decisions" — and §32.14 caps it at 2000.

What settled it: §22.1 makes an English-only embedding unusable by definition, so the
candidates were the multilingual models the already-provisioned inference account serves.
Every one of them — `BAAI/bge-m3`, `intfloat/multilingual-e5-large`,
`Qwen/Qwen3-Embedding-0.6B` — returns 1024 dimensions, verified by live call on
2026-08-26. Choosing the dimension every viable candidate shares means a model change
stays a configuration change (§30.3) rather than a migration.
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
    """Something true about the student. What §11.7's interim behaviour supersedes on a
    university or major change, rather than deleting or blending (§32.46)."""

    SAFETY_SENSITIVE = "safety_sensitive"
    """A fact adjacent to a guardrail. **Never acted on where it would conflict with
    one**, and the conflict is resolved silently — §12.2 of the blueprint settles that no
    "your memory was overridden" surface exists, because it should be rare by design."""


class MemoryStatus(StrEnum):
    """Whether a fact still applies (§11.3)."""

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    """Set by the system, never by the student, and never in place of their delete."""


def _enum(python_type: type[StrEnum], name: str) -> Enum:
    """A native Postgres enum storing the members' values, not their names."""
    return Enum(
        python_type,
        name=name,
        native_enum=True,
        values_callable=lambda enum_type: [member.value for member in enum_type],
    )


class UserMemory(Base, UserScopedMixin):
    """§11.2's `user_memories`: one plain-language fact about one student."""

    __tablename__ = "user_memories"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_memories_user_id_users"),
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
        _enum(MemoryCategory, "memory_category"), nullable=False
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
        _enum(MemoryStatus, "memory_status"), nullable=False
    )

    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIMENSIONS), default=None
    )
    """The `content` field embedded — **secondary ranking only, never the record of
    truth** (§11.2).

    Nullable, and that is the whole reliability story of this column. A fact is written
    the moment it is known and embedded afterwards; an edit re-embeds asynchronously and
    §11.4 says the row "remains readable and rankable with its previous embedding in the
    interim". A null here means the vector arm cannot rank this row yet, which degrades
    the ranking rather than hiding the fact — the same posture §11.6 takes toward the
    store being unreachable entirely.
    """

    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )
    """When the fact last changed (§11.2).

    Read by §11.5's recency weighting, so it tracks the fact rather than the row: an
    edited memory is recent again, which is correct — the student just told Eulen the
    fact still matters.
    """
