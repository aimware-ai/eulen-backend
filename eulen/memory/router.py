"""§26.2's Memory routes — the panel, as direct relational CRUD (§11.4, §4.6).

**No framework mediates this** (§11.4, `EULEN_MEMORY_ARCHITECTURE.md` §2.2). Read is a
`SELECT` scoped to the student, edit is an `UPDATE`, delete is a `DELETE`. That is the
whole design, and it is the reason the memory layer was built rather than adopted: all
three evaluated frameworks turned out to lack per-fact addressing, which is exactly what
an editable panel needs.

**A student's delete is a real delete** (§4.6). Not a soft flag, not a status change — the
row is gone. The `superseded` status exists for a *system*-initiated staleness resolution
(§11.3), which is a different operation with a different actor and is never reachable from
this router.

**The panel is first-person and visible by design** (`EULEN_UX_BLUEPRINT.md` §6.6). What
these routes return is the same text the model is shown, so a student reading their panel
is reading what Eulen actually knows rather than a rendering of it.

**The panel lists every fact Eulen still holds, including those set aside** (§11.7). A fact
that depends on a university or major the student has left is not shown to the model, but it
is stored, so it is listed — marked `applies_now: false` and naming what it depends on — and
can be corrected, re-tied or deleted like any other. A panel that hid it would make "what
Eulen remembers" untrue in exactly the case where a student is most likely to ask.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.accounts.models import Language, Major, University, User
from eulen.accounts.reference import Entity, display_name
from eulen.chat.runtime import runtime_of as chat_runtime_of
from eulen.chat.schemas import MemoryCreate, MemoryPage, MemoryPatch, MemoryResponse
from eulen.memory import service
from eulen.memory.models import MemoryAnchor, MemoryCategory, StudentContext, UserMemory

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["memory"])


async def _names(
    session: AsyncSession, entity: type[Entity], ids: set[uuid.UUID], arabic: bool
) -> dict[uuid.UUID, str]:
    """The reference entities' names in the reader's language, keyed by id."""
    if not ids:
        return {}
    found = await session.execute(select(entity).where(entity.id.in_(ids)))
    return {row.id: display_name(row, arabic) for row in found.scalars().all()}


async def _render(
    session: AsyncSession, entries: Sequence[service.Held], *, arabic: bool
) -> tuple[MemoryResponse, ...]:
    """Facts as the panel renders them, with what each depends on named once for all of them.

    The one place a `MemoryResponse` is built, so a fact reads the same from `GET`, `POST`
    and `PATCH`: what it depends on, and whether the student's present context applies it.
    """
    universities = await _names(
        session,
        University,
        {e.memory.university_id for e in entries if e.memory.university_id is not None},
        arabic,
    )
    majors = await _names(
        session,
        Major,
        {e.memory.major_id for e in entries if e.memory.major_id is not None},
        arabic,
    )
    return tuple(
        MemoryResponse(
            id=entry.memory.id,
            content=entry.memory.content,
            category=entry.memory.category.value,
            created_at=entry.memory.created_at,
            updated_at=entry.memory.updated_at,
            depends_on=MemoryAnchor.of(entry.memory.university_id, entry.memory.major_id),
            university=(
                universities.get(entry.memory.university_id)
                if entry.memory.university_id is not None
                else None
            ),
            major=majors.get(entry.memory.major_id) if entry.memory.major_id is not None else None,
            applies_now=entry.applies_now,
            applies_to_every_answer=entry.memory.standing,
        )
        for entry in entries
    )


def _unmet(anchor: MemoryAnchor, context: StudentContext) -> errors.ApiError | None:
    """A refusal where the student asked for a dependency their profile cannot supply.

    A fact tied to a university the profile does not name would be tied to nothing while
    claiming to be tied to something, and would apply everywhere. The route says so instead:
    the same 422 every request that is well-formed and does not cohere gets
    (`errors.invalid_scope`), with the reason where a client reads facts rather than prose.
    """
    missing = service.unmet(anchor, context)
    if not missing:
        return None
    return errors.invalid_scope(
        "This fact depends on the student's " + " and ".join(missing) + ", which the profile "
        "does not name yet."
    )


async def _embed_later(request: Request, memory_id: uuid.UUID) -> None:
    """Enqueue the fact's embedding, charged to the student who wrote it (§11.4, §18.9).

    After the write commits, so the job always finds the row. With no broker the fact simply
    stays rankable on its other two arms (§11.6) — a write is never refused over its vector.
    """
    chat = chat_runtime_of(request)
    if chat.embed is None or chat.queue is None or chat.queue_of is None:
        return
    try:
        await chat.queue.enqueue_job(
            "embed_memory", str(memory_id), panel=True, _queue_name=chat.queue_of("embed_memory")
        )
    except Exception:
        logger.warning("A fact's embedding could not be enqueued; it ranks without one")


async def _owned(request: Request, memory_id: uuid.UUID, user_id: uuid.UUID) -> UserMemory | None:
    """One fact, scoped to its owner.

    The tenant filter is in the query rather than a check after it (§32.21): a filter that
    runs is stronger than a comparison somebody has to remember to write, and this table
    holds the most personal rows in the schema.
    """
    async with runtime_of(request).database.session() as session:
        found = await session.execute(
            select(UserMemory).where(UserMemory.id == memory_id, UserMemory.user_id == user_id)
        )
        memory = found.scalars().first()
        if memory is not None:
            session.expunge(memory)
        return memory


@router.get("/memories", summary="What Eulen remembers")
async def list_memories(request: Request, principal: PrincipalDep) -> MemoryPage:
    """The panel's whole read (§11.4).

    Every active fact, each marked with whether it applies to the student now (§11.7). A
    superseded row is retained for the audit trail — "why does it think I'm still in my old
    major" (§11.3) — and is not something Eulen still believes, so showing it in a panel
    titled "what I remember" would be showing the wrong thing. A fact set aside because the
    student moved is different: Eulen still holds it, so it is listed.
    """
    arabic = principal.user.preferred_language is Language.AR
    async with runtime_of(request).database.session() as session:
        entries = await service.held(session, principal.user_id)
        memories = await _render(session, entries, arabic=arabic)
        session.expunge_all()
    return MemoryPage(memories=memories)


@router.post("/memories", summary="Tell Eulen something", status_code=status.HTTP_201_CREATED)
async def create_memory(
    request: Request, principal: PrincipalDep, body: MemoryCreate
) -> MemoryResponse:
    """A fact the student wrote themselves.

    Filed as a `preference`, and the category is not a field the client may set (§8.5):
    `safety_sensitive` is the one value with a precedence implication, and a client that
    could choose it could file its own facts under it. `source_turn_id` is null, which is
    §11.2's provenance saying truthfully that no turn produced this — the student did.

    What it depends on is theirs to say (§11.7). A stated `depends_on` is final: it ties the
    fact to the university or major their profile holds now, or to nothing. Unstated, the fact
    is tied to whichever of the two its words name (`service.bound`), so a fact about where they
    study retires with the context when they move, as the judge's facts do.

    **At `PER_USER_CEILING` it is refused, `409 memory_full`** (§11.5, §32.77). The student
    asked for this fact; making room would mean quietly superseding another, which leaves the
    panel — so a fact they may have wanted would be gone to satisfy a request they did not
    know had a price. They can delete any fact, applied or set aside, and ask again.
    """
    arabic = principal.user.preferred_language is Language.AR
    async with runtime_of(request).database.session() as session:
        student = await session.get(User, principal.user_id)
        if student is None:  # pragma: no cover — the principal is an account
            raise errors.not_found()
        context = service.context_of(student)
        if body.depends_on is not None:
            refusal = _unmet(body.depends_on, context)
            if refusal is not None:
                raise refusal
            anchored_to = service.tie(body.depends_on, context)
        else:
            anchored_to = await service.binding(
                session, StudentContext(university_id=None, major_id=None), body.content, context
            )
        try:
            memory = await service.add(
                session,
                principal.user_id,
                content=body.content,
                category=MemoryCategory.PREFERENCE,
                source_turn_id=None,
                anchored_to=anchored_to,
                standing=body.applies_to_every_answer,
            )
        except service.MemoryFullError as full:
            # Refused, never paid for by giving up another fact (§32.77): the student asked
            # for this one, and the panel shows them everything they could delete instead.
            raise errors.memory_full(limit=full.limit, stored=full.stored) from full
        # Rendered inside the session: `updated_at` carries an `onupdate`, so it is
        # expired after a flush and reading it on a detached row would raise rather than
        # return the value the database just wrote.
        [rendered] = await _render(
            session,
            [service.Held(memory=memory, applies_now=service.holds(memory, context))],
            arabic=arabic,
        )
    await _embed_later(request, rendered.id)
    return rendered


@router.patch("/memories/{memory_id}", summary="Correct something Eulen remembers")
async def edit_memory(
    request: Request, principal: PrincipalDep, memory_id: uuid.UUID, patch: MemoryPatch
) -> MemoryResponse:
    """Change a fact's text, what it depends on, or both (§11.4, §11.7).

    A new text clears the embedding and recomputes it asynchronously; the row stays readable
    and rankable on its other arms in the interim (§11.4, §11.5). Changing only what it
    depends on leaves the embedding, because the words are the same — and is how a fact set
    aside by a move is brought back (`general`) or re-tied to where the student is now. A new
    text with no `depends_on` keeps what the fact depended on, and is tied as well to the
    present university or major it names (`service.bound`); a stated `depends_on` is final.
    """
    memory = await _owned(request, memory_id, principal.user_id)
    if memory is None:
        raise errors.not_found()
    arabic = principal.user.preferred_language is Language.AR
    async with runtime_of(request).database.session() as session:
        student = await session.get(User, principal.user_id)
        if student is None:  # pragma: no cover — the principal is an account
            raise errors.not_found()
        context = service.context_of(student)
        anchored_to: StudentContext | None = None
        if patch.depends_on is not None:
            refusal = _unmet(patch.depends_on, context)
            if refusal is not None:
                raise refusal
            anchored_to = service.tie(patch.depends_on, context)
        elif patch.content is not None:
            anchored_to = await service.binding(
                session,
                StudentContext(university_id=memory.university_id, major_id=memory.major_id),
                patch.content,
                context,
            )
        merged = await session.merge(memory)
        await service.edit(
            session,
            merged,
            content=patch.content,
            anchored_to=anchored_to,
            standing=patch.applies_to_every_answer,
        )
        await session.refresh(merged)
        [rendered] = await _render(
            session,
            [service.Held(memory=merged, applies_now=service.holds(merged, context))],
            arabic=arabic,
        )
    if patch.content is not None:
        await _embed_later(request, memory_id)
    return rendered


@router.delete(
    "/memories/{memory_id}",
    summary="Make Eulen forget something",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_memory(
    request: Request, principal: PrincipalDep, memory_id: uuid.UUID
) -> Response:
    """§4.6's hard delete — a student pressing that button gets a real delete.

    Never a soft flag. §4.6 lists three deletion semantics precisely so this one is not
    quietly converted into another, and `EULEN_MEMORY_ARCHITECTURE.md` §2.2 states it in
    the same words: "a real `DELETE FROM user_memories WHERE id = ?` — never a soft flag,
    when it's the student pressing the button."
    """
    memory = await _owned(request, memory_id, principal.user_id)
    if memory is None:
        raise errors.not_found()
    async with runtime_of(request).database.session() as session:
        merged = await session.merge(memory)
        await service.delete(session, merged)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
